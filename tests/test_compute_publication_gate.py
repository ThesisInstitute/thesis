"""POLICYENGINE.md §0.2: an uncertified PolicyEngine run is inadmissible for a
published number. These tests pin the rule end to end, offline:

  - certification_note certifies exactly the measured, validated, manifest-
    matching stack (Hypothesis properties over small version pools, once with
    the manifest stack given and once through the real manifest parser);
  - the publication gate (attach_compute.publishable_compute_row, mirrored by
    the site's isPublishableCompute) agrees with the shared fixture and with
    compute_block's own certification (differential);
  - the attach registry cannot carry a certification its run artifacts did not
    emit: every row that claims certification must be grounded by its run's
    artifacts, every submitted row is verified, and every committed bill row is
    exactly a registered, verified row;
  - both gates require string provenance (a shared grid of non-string values);
  - the Modal driver reports versions it measured in the container, not its pins.
"""

from __future__ import annotations

import ast
import copy
import importlib
import json
import sys
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "tools"))
pe = importlib.import_module("policyengine")
attach = importlib.import_module("attach_compute")

FIXTURE = ROOT / "tests" / "fixtures" / "compute_publishability_cases.json"
FIXTURE_DATA = json.loads(FIXTURE.read_text(encoding="utf-8"))
CASES = FIXTURE_DATA["cases"]
GRID = FIXTURE_DATA["type_grid"]
REFORM = {"gov.irs.credits.ctc.refundable.phase_in.threshold": {"2026-01-01.2100-12-31": 0}}

VERSIONS = st.sampled_from([None, "", "1.764.6", "1.784.3"])
CORES = st.sampled_from([None, "3.26.11", "3.23.6"])
SOURCES = st.sampled_from([None, "", "metadata-api", "structural-only",
                           "policyengine-us@1.764.6", "policyengine-us@1.784.3",
                           "policyengine-us@unknown"])
STACKS = st.one_of(
    st.none(),
    st.fixed_dictionaries({"policyengine-us": st.sampled_from(["1.764.6", "1.784.3"]),
                           "policyengine-core": st.sampled_from([None, "3.26.11"])}),
)


# --------------------------------------------------------------------------- #
# shared oracle                                                                #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_gate_matches_shared_fixture(case):
    assert attach.publishable_compute_row(case["row"]) is case["publishable"]


def test_fixture_covers_both_verdicts_and_the_july_rows():
    verdicts = {c["publishable"] for c in CASES}
    assert verdicts == {True, False}
    names = " ".join(c["name"] for c in CASES)
    assert "July 2026" in names and "prb4" in names


# --------------------------------------------------------------------------- #
# certification_note: certified <=> the full rule                              #
# --------------------------------------------------------------------------- #
@settings(max_examples=400, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(stack=STACKS, running=VERSIONS, core=CORES, validated=SOURCES)
def test_certified_iff_measured_validated_and_manifest_matching(
        monkeypatch, stack, running, core, validated):
    monkeypatch.setattr(pe, "certified_stack", lambda build=None: stack)
    note = pe.certification_note("build-x", running, running_core_version=core,
                                 validated_against=validated)
    expected = (
        stack is not None
        and running is not None
        and running == stack["policyengine-us"]
        and (stack["policyengine-core"] is None or core == stack["policyengine-core"])
        and validated == f"policyengine-us@{running}"
    )
    assert note["certified"] is expected
    # Every refusal says why; a certification never carries a warning.
    assert (note["warning"] is None) is expected
    assert note["build"] == "build-x"


# The same property through the real manifest parser (Sol review r1: the one
# above takes the parsed stack as given, so it cannot see a parser defect).
_US_NAMES = st.sampled_from(["policyengine-us", "PolicyEngine_US", "policyengine-uk", None])
_CORE_NAMES = st.sampled_from(["policyengine-core", "policyengine.core", "policyengine", None])
_SPECS = st.sampled_from(["==1.764.6", "==1.784.3", "==3.26.11", "==3.23.6", ">=3.26.11,<4",
                          "==3.*", "===3.26.11", ">=1.764.6", "", None])


ABSENT = "<key absent>"  # distinct from an explicit JSON null (Sol review r2, finding 3)


def _entries(names):
    entry = st.fixed_dictionaries({"name": names, "specifier": _SPECS})
    return st.one_of(st.just(ABSENT), st.none(), st.lists(entry, max_size=2), entry)


def _norm(name):
    return name.replace("_", "-").replace(".", "-").lower() if isinstance(name, str) else None


def _sole_exact_pin(entries, package):
    """(applies, version): the reference reading of one manifest package list.
    Only an absent key or an empty list leaves the package unconstrained."""
    if entries == ABSENT or entries == []:
        return False, None
    if (not isinstance(entries, list) or len(entries) != 1
            or _norm(entries[0]["name"]) != package):
        return True, "REFUSE"
    spec = entries[0]["specifier"]
    if not isinstance(spec, str) or not spec.startswith("==") or spec.startswith("==="):
        return True, "REFUSE"
    version = spec[2:]
    return True, (version if version and "*" not in version and "," not in version else "REFUSE")


@settings(max_examples=600, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(model=_entries(_US_NAMES), core=_entries(_CORE_NAMES),
       running=st.sampled_from(["1.764.6", "1.784.3"]), running_core=CORES)
def test_certified_iff_manifest_pins_exactly_what_ran(monkeypatch, model, core, running, running_core):
    manifest = {}
    if model != ABSENT:
        manifest["compatible_model_packages"] = model
    if core != ABSENT:
        manifest["compatible_core_packages"] = core

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return json.dumps(manifest).encode()

    monkeypatch.setattr(pe, "_CERT_CACHE", {})
    monkeypatch.setattr(pe.urllib.request, "urlopen", lambda *a, **k: _Response())
    note = pe.certification_note("probe", running, running_core_version=running_core,
                                 validated_against=f"policyengine-us@{running}")
    has_model, us_pin = _sole_exact_pin(model, "policyengine-us")
    has_core, core_pin = _sole_exact_pin(core, "policyengine-core")
    expected = (has_model and us_pin == running
                and (not has_core or (core_pin != "REFUSE" and core_pin == running_core)))
    assert note["certified"] is expected
    assert (note["warning"] is None) is expected


# --------------------------------------------------------------------------- #
# differential: gate(compute_block row) == compute_block certification         #
# --------------------------------------------------------------------------- #
@settings(max_examples=400, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(stack=STACKS, running=VERSIONS, core=CORES, source=SOURCES,
       checked=st.booleans(), engine=st.sampled_from(["modal", "local", "api"]))
def test_gate_agrees_with_compute_block_certification(
        monkeypatch, stack, running, core, source, checked, engine):
    monkeypatch.setattr(pe, "certified_stack", lambda build=None: stack)
    run = pe.EconomyRun("ok", 2026, "us", "us", REFORM, None, 2,
                        impact={"budgetary_impact": -1.0e9}, engine=engine,
                        dataset="build-x", pe_us_version=running, pe_core_version=core,
                        param_source=source or "", checked_existence=checked)
    row = pe.compute_block(run)
    assert attach.publishable_compute_row(row) is row["certification"]["certified"]
    if engine == "api":
        assert row["certification"]["certified"] is False


def _grid_rows():
    for value in GRID["values"]:
        for field in GRID["row_fields"]:
            row = copy.deepcopy(CASES[0]["row"])
            row[field] = copy.deepcopy(value)
            yield f"{field}={value!r}", row
        for field in GRID["certification_fields"]:
            row = copy.deepcopy(CASES[0]["row"])
            row["certification"][field] = copy.deepcopy(value)
            yield f"certification.{field}={value!r}", row


def test_gate_requires_string_provenance():
    # Sol review r1, finding 3. The site suite walks the same grid.
    assert attach.publishable_compute_row(CASES[0]["row"])
    rows = list(_grid_rows())
    assert len(rows) == len(GRID["values"]) * (len(GRID["row_fields"]) + len(GRID["certification_fields"]))
    for label, row in rows:
        assert attach.publishable_compute_row(row) is False, label


def test_gate_withholds_every_non_ok_status(monkeypatch):
    monkeypatch.setattr(pe, "certified_stack", lambda build=None:
                        {"policyengine-us": "1.764.6", "policyengine-core": "3.26.11"})
    for status in ("pending", "error"):
        run = pe.EconomyRun(status, 2026, "us", "us", REFORM, None, 2, engine="modal",
                            dataset="build-x", pe_us_version="1.764.6",
                            pe_core_version="3.26.11",
                            param_source="policyengine-us@1.764.6", checked_existence=True)
        assert not attach.publishable_compute_row(pe.compute_block(run))


# --------------------------------------------------------------------------- #
# the record: committed rows == registry rows == run artifacts                 #
# --------------------------------------------------------------------------- #
def _bill_rows():
    for path in sorted((ROOT / "bills").glob("*.json")):
        if path.name.endswith(".mapped.json"):
            continue
        bill = json.loads(path.read_text(encoding="utf-8"))
        for index, provision in enumerate(bill.get("provisions", [])):
            if provision.get("compute"):
                yield path.stem, index, provision["compute"]


def test_every_committed_compute_row_is_a_registered_row():
    seen = list(_bill_rows())
    assert seen, "expected at least the S.3596 compute row"
    for slug, index, rows in seen:
        assert (slug, index) in attach.ROWS, f"{slug}[{index}] compute rows bypass the registry"
        assert rows == attach.ROWS[(slug, index)], (
            f"{slug}[{index}] differs from its registry rows — rows reach bills/*.json "
            "only through scripts/tools/attach_compute.py")


@pytest.mark.parametrize("key", sorted(attach.ROWS), ids=lambda k: f"{k[0]}[{k[1]}]")
def test_registry_rows_verify_against_their_run_artifacts(key):
    rows = attach.ROWS[key]
    attach._check_certification_claims(rows)
    attach._verify_against_artifacts(key[0], key[1], rows)


def test_s3596_row_is_publishable_at_exact_runtime():
    (row,) = attach.ROWS[("s3596-119", 0)]
    assert attach.publishable_compute_row(row)
    cert = row["certification"]
    assert cert["running_model_version"] == cert["certified_model_version"] == "1.764.6"
    assert cert["running_core_version"] == cert["certified_core_version"] == "3.26.11"
    assert cert["validated_against"] == "policyengine-us@1.764.6"
    (artifacts,) = attach.GROUNDING[("s3596-119", 0)]
    econ = json.loads(artifacts["economy"].read_text(encoding="utf-8"))
    sweep = json.loads(artifacts["sweep"].read_text(encoding="utf-8"))
    assert econ["versions_measured_in_container"] is True
    assert sweep["versions_measured_in_container"] is True
    assert sweep["certification"]["certified"] is True
    assert "claimed-tier" not in json.dumps(row)


def _mutated(mutate):
    rows = copy.deepcopy(attach.ROWS[("s3596-119", 0)])
    mutate(rows[0])
    return rows


@pytest.mark.parametrize("mutate", [
    lambda r: r["certification"].__setitem__("certified", False),
    lambda r: r["certification"].__setitem__("validated_against", "policyengine-us@1.784.3"),
    lambda r: r["certification"].pop("running_core_version"),
    lambda r: r.__setitem__("param_source", "policyengine-us@1.784.3"),
    lambda r: r.__setitem__("pe_us_version", "1.784.3"),
    lambda r: r.__setitem__("pe_core_version", "3.23.6"),
    lambda r: r.__setitem__("budgetary_impact", r["budgetary_impact"] * 1.01),
    lambda r: r.__setitem__("ten_year_budgetary_impact", r["ten_year_budgetary_impact"] * 1.01),
    lambda r: r.__setitem__("poverty_child_pct_change", r["poverty_child_pct_change"] * 1.01),
    lambda r: r.__setitem__("beneficiaries_share", r["beneficiaries_share"] + 0.001),
    lambda r: r.__setitem__("budgetary_impact", str(r["budgetary_impact"])),
], ids=["flip-certified", "off-version-validation", "drop-core", "param-source",
        "model-version", "core-version", "2026-figure", "ten-year-figure", "child-poverty",
        "people-gaining", "figure-as-text"])
def test_hand_edited_registry_rows_are_refused(mutate):
    rows = _mutated(mutate)
    with pytest.raises(SystemExit):
        attach._check_certification_claims(rows)
        attach._verify_against_artifacts("s3596-119", 0, rows)


def test_certified_row_without_grounding_is_refused(monkeypatch):
    # Sol review r1, finding 2: a new registry entry copying a certified row
    # with an invented figure passed because a missing grounding returned early.
    key = ("future-certified-row", 0)
    rows = copy.deepcopy(attach.ROWS[("s3596-119", 0)])
    rows[0]["budgetary_impact"] = -1e15
    monkeypatch.setitem(attach.ROWS, key, rows)
    attach._check_certification_claims(rows)  # internally consistent, so this passes
    with pytest.raises(SystemExit, match="no run artifacts ground it"):
        attach._verify_against_artifacts(*key, rows)


@pytest.mark.parametrize("second", [
    lambda r: r.__setitem__("budgetary_impact", -1e15),
    lambda r: r.__setitem__("year", 2027),
    lambda r: r.__setitem__("reform", {"gov.irs.credits.ctc.amount.base[0].amount": {
        "2026-01-01.2100-12-31": 3000}}),
], ids=["same-run-invented-figure", "another-year", "another-reform"])
def test_every_submitted_row_is_verified(second):
    # Sol review r1, finding 2: only rows[0] was checked.
    rows = [copy.deepcopy(row) for row in attach.ROWS[("s3596-119", 0)] * 2]
    second(rows[1])
    assert attach.publishable_compute_row(rows[0])
    attach._verify_against_artifacts("s3596-119", 0, rows[:1])  # the first row alone is fine
    with pytest.raises(SystemExit):
        attach._check_certification_claims(rows)
        attach._verify_against_artifacts("s3596-119", 0, rows)


def test_grounded_row_needs_every_artifact(monkeypatch, tmp_path):
    (ground,) = attach.GROUNDING[("s3596-119", 0)]
    for name in ("economy", "sweep"):
        moved = dict(ground, **{name: tmp_path / "missing.json"})
        monkeypatch.setitem(attach.GROUNDING, ("s3596-119", 0), [moved])
        with pytest.raises(SystemExit, match="run artifacts missing"):
            attach._verify_against_artifacts("s3596-119", 0, attach.ROWS[("s3596-119", 0)])


# Sol review r2, finding 1: grounding must not pair artifacts of different runs.
# Each case copies the committed artifacts, changes one, and points GROUNDING at
# the copies; the committed registry row must then be refused.
def _sweep_shift(sweep):
    for y in sweep["years"]:
        y["year"] += 1


def _move_first_year(sweep, rel):
    """Change the first year's figure and the total together, so the sweep still
    re-sums and only its agreement with the economy run breaks."""
    delta = sweep["years"][0]["budgetary_impact"] * rel
    sweep["years"][0]["budgetary_impact"] += delta
    sweep["ten_year_budgetary_impact"] += delta


def _sweep_2027_as_2026(sweep, econ):
    econ["year"] = 2027
    econ["budget"]["budgetary_impact"] = sweep["years"][1]["budgetary_impact"]


# case: (which artifact, change, the refusal it must hit). Pinning the message
# makes each case exercise its own check, not a later one that happens to fire.
CROSS_RUN = {
    # The review's probe: a 2027 economy run under the 2026 compute-row.
    "economy-2027-under-2026-row": ("both", _sweep_2027_as_2026, r"DRIFT in economy year"),
    "economy-other-reform": ("economy", lambda e: e.__setitem__("reform", {"gov.x": {"2026-01-01.2100-12-31": 1}}),
                             r"DRIFT in economy reform"),
    "economy-other-dataset": ("economy", lambda e: e.__setitem__("dataset", "populace-other-build"),
                              r"DRIFT in economy dataset"),
    "economy-other-core": ("economy", lambda e: e.__setitem__("pe_core_version", "3.23.6"),
                           r"DRIFT in economy pe_core_version"),
    "economy-unmeasured": ("economy", lambda e: e.__setitem__("versions_measured_in_container", False),
                           r"economy artifact does not carry versions measured"),
    "economy-unchecked-validation": ("economy", lambda e: e["validation"].__setitem__("checked_existence", False),
                                     r"economy artifact's reform validation did not check"),
    "economy-off-version-validation": ("economy", lambda e: e["validation"].__setitem__(
        "param_source", "policyengine-us@1.784.3"), r"DRIFT in economy param_source"),
    "economy-figure-not-compute-row": ("economy", lambda e: e["budget"].__setitem__(
        "budgetary_impact", e["budget"]["budgetary_impact"] * 1.00001),
        r"compute-row budgetary_impact .* != economy artifact"),
    # The compute-row artifact alone moves: only the one-run reconciliation sees it.
    "compute-row-budget-not-economy": ("compute_row", lambda b: b.__setitem__(
        "budgetary_impact", b["budgetary_impact"] * 1.00001),
        r"compute-row budgetary_impact .* != economy artifact"),
    "compute-row-poverty-not-economy": ("compute_row", lambda b: b.__setitem__(
        "poverty_child_pct_change", b["poverty_child_pct_change"] + 1e-6),
        r"compute-row poverty_child_pct_change .* != economy artifact"),
    "sweep-other-reform": ("sweep", lambda w: w.__setitem__("reform", {"gov.x": {"2026-01-01.2100-12-31": 1}}),
                           r"DRIFT in sweep reform"),
    "sweep-unmeasured": ("sweep", lambda w: w.__setitem__("versions_measured_in_container", False),
                         r"sweep artifact does not carry versions measured"),
    "sweep-off-version-validation": ("sweep", lambda w: w["validation"].__setitem__(
        "param_source", "policyengine-us@1.784.3"), r"DRIFT in sweep param_source"),
    "sweep-other-certification": ("sweep", lambda w: w["certification"].__setitem__(
        "validated_against", "policyengine-us@1.784.3"), r"DRIFT in sweep certification"),
    "sweep-years-shifted": ("sweep", _sweep_shift, r"row year 2026 is outside the sweep's"),
    "sweep-nine-years": ("sweep", lambda w: w.__setitem__("years", w["years"][:9]),
                         r"are not ten consecutive years"),
    "sweep-total-not-its-years": ("sweep", lambda w: w.__setitem__(
        "ten_year_budgetary_impact", w["ten_year_budgetary_impact"] * 1.00001), r"sweep years re-sum to"),
    "sweep-row-year-not-economy": ("sweep", lambda w: _move_first_year(w, 1e-5),
                                   r"sweep 2026 figure .* != economy artifact"),
}


def _ground_copies(monkeypatch, tmp_path, which=None, change=None):
    (ground,) = attach.GROUNDING[("s3596-119", 0)]
    data = {k: json.loads(v.read_text(encoding="utf-8")) for k, v in ground.items()}
    if which == "both":
        change(data["sweep"], data["economy"])
    elif which:
        change(data[which])
    copies = {}
    for k, value in data.items():
        copies[k] = tmp_path / f"{k}.json"
        copies[k].write_text(json.dumps(value), encoding="utf-8")
    monkeypatch.setitem(attach.GROUNDING, ("s3596-119", 0), [copies])


def test_copied_artifacts_still_verify(monkeypatch, tmp_path):
    _ground_copies(monkeypatch, tmp_path)
    attach._verify_against_artifacts("s3596-119", 0, attach.ROWS[("s3596-119", 0)])


@pytest.mark.parametrize("case", CROSS_RUN, ids=list(CROSS_RUN))
def test_grounding_refuses_artifacts_of_another_run(monkeypatch, tmp_path, case):
    which, change, refusal = CROSS_RUN[case]
    _ground_copies(monkeypatch, tmp_path, which, change)
    rows = copy.deepcopy(attach.ROWS[("s3596-119", 0)])
    if case == "economy-2027-under-2026-row":
        # The registry row transcribes the 2027 figure, as in the review's probe.
        (econ,) = [json.loads(p.read_text()) for k, p in attach.GROUNDING[("s3596-119", 0)][0].items()
                   if k == "economy"]
        rows[0]["budgetary_impact"] = econ["budget"]["budgetary_impact"]
    with pytest.raises(SystemExit, match=refusal):
        attach._verify_against_artifacts("s3596-119", 0, rows)


def test_ten_year_window_must_be_the_sweeps_years():
    # Sol review r2, finding 2: the card shows this label beside the ten-year figure.
    rows = _mutated(lambda r: r.__setitem__("ten_year_window", "2027-2036"))
    with pytest.raises(SystemExit, match="ten_year_window"):
        attach._verify_against_artifacts("s3596-119", 0, rows)


def test_certified_claim_without_consistent_provenance_is_refused():
    rows = _mutated(lambda r: r["certification"].pop("validated_against"))
    with pytest.raises(SystemExit, match="claims certified: true"):
        attach._check_certification_claims(rows)


def test_uncertified_rows_may_attach_and_are_withheld(tmp_path, monkeypatch):
    bills = tmp_path / "bills"
    bills.mkdir()
    (bills / "x.json").write_text(json.dumps({"provisions": [{"title": "s"}]}))
    monkeypatch.setattr(attach, "BILLS_DIR", bills)
    row = copy.deepcopy(CASES[0]["row"])
    row["certification"]["certified"] = False
    row["certification"]["warning"] = "UNCERTIFIED PAIRING: test"
    attach.attach("x", 0, [row])
    stored = json.loads((bills / "x.json").read_text())["provisions"][0]["compute"]
    assert stored == [row] and not attach.publishable_compute_row(stored[0])


# --------------------------------------------------------------------------- #
# the driver: measured in-container, never the pin constants                   #
# --------------------------------------------------------------------------- #
DRIVER = ast.parse((ROOT / "scripts" / "tools" / "modal_economy.py").read_text(encoding="utf-8"))


def _function(name):
    (fn,) = [n for n in ast.walk(DRIVER) if isinstance(n, ast.FunctionDef) and n.name == name]
    return fn


def _calls(fn):
    return [n for n in ast.walk(fn) if isinstance(n, ast.Call)]


def _call_name(call):
    f = call.func
    return f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)


def test_container_measures_and_validates_before_any_microsim():
    fn = _function("economy")
    lines = {}
    for call in _calls(fn):
        lines.setdefault(_call_name(call), []).append(call.lineno)
    first_sim = min(lines["Microsimulation"])
    assert min(lines["require_runtime_stack"]) < first_sim
    assert min(lines["validate_reform"]) < first_sim


def _refuses(stmt):
    return isinstance(stmt, ast.If) and any(isinstance(n, ast.Raise) for n in stmt.body)


def test_container_refuses_failed_or_off_version_validation_before_any_microsim():
    # Sol review r2: deleting a refusal branch passed the call-order test above.
    # Both refusals must be unconditional statements of economy() itself, ahead
    # of the first Microsimulation: an invalid reform, and validation run against
    # anything but the measured running model.
    fn = _function("economy")
    first_sim = min(c.lineno for c in _calls(fn) if _call_name(c) == "Microsimulation")
    prelude = [stmt for stmt in fn.body if stmt.lineno < first_sim]
    invalid = [stmt for stmt in prelude if _refuses(stmt)
               and isinstance(stmt.test, ast.UnaryOp) and isinstance(stmt.test.op, ast.Not)
               and isinstance(stmt.test.operand, ast.Attribute) and stmt.test.operand.attr == "ok"]
    assert len(invalid) == 1, "economy() must raise when the reform fails validation"
    off_version = [stmt for stmt in prelude if _refuses(stmt) and isinstance(stmt.test, ast.Compare)
                   and isinstance(stmt.test.ops[0], ast.NotEq)
                   and any(isinstance(n, ast.Attribute) and n.attr == "param_source"
                           for n in ast.walk(stmt.test))
                   and any(isinstance(n, ast.Name) and n.id == "stack" for n in ast.walk(stmt.test))]
    assert len(off_version) == 1, ("economy() must raise when validation ran against anything "
                                   "but the measured running model")
    measured = [stmt for stmt in prelude if isinstance(stmt, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "stack" for t in stmt.targets)
                and isinstance(stmt.value, ast.Call) and _call_name(stmt.value) == "require_runtime_stack"]
    assert len(measured) == 1 and measured[0].lineno < off_version[0].lineno


def test_container_reports_measured_versions_not_pins():
    fn = _function("economy")
    returns = [n.value for n in ast.walk(fn) if isinstance(n, ast.Return)]
    (result,) = [r for r in returns if isinstance(r, ast.Dict)
                 and any(isinstance(k, ast.Constant) and k.value == "pe_us_version" for k in r.keys)]
    fields = {k.value: v for k, v in zip(result.keys, result.values) if isinstance(k, ast.Constant)}
    for key in ("pe_us_version", "pe_core_version"):
        names = {n.id for n in ast.walk(fields[key]) if isinstance(n, ast.Name)}
        assert "stack" in names and not names & {"PE_US", "PE_CORE"}, key
    assert isinstance(fields["versions_measured_in_container"], ast.Constant)
    assert fields["versions_measured_in_container"].value is True
    assert "validation" in fields


def test_entrypoints_record_only_measured_results():
    for name in ("_record", "sweep"):
        assert "_measured" in {_call_name(c) for c in _calls(_function(name))}, name
    # No recorded artifact may take its versions from the install pins.
    for name in ("_record", "sweep", "main"):
        names = {n.id for n in ast.walk(_function(name)) if isinstance(n, ast.Name)}
        assert not names & {"PE_US", "PE_CORE"}, name
