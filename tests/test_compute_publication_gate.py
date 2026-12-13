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
import hashlib
import importlib
import json
import math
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
    manifest = {"build": {"build_id": "probe"}}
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
    monkeypatch.setattr(pe, "_FETCH_PROBLEM", {})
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
       checked=st.booleans(), engine=st.sampled_from(["modal", "local", "api"]),
       status=st.sampled_from(["ok", "error", "pending"]))
def test_gate_agrees_with_compute_block_certification(
        monkeypatch, stack, running, core, source, checked, engine, status):
    monkeypatch.setattr(pe, "certified_stack", lambda build=None: stack)
    run = pe.EconomyRun(status, 2026, "us", "us", REFORM, None, 2,
                        impact={"budgetary_impact": -1.0e9}, engine=engine,
                        dataset="build-x", pe_us_version=running, pe_core_version=core,
                        param_source=source or "", checked_existence=checked)
    row = pe.compute_block(run)
    assert attach.publishable_compute_row(row) is row["certification"]["certified"]
    if engine == "api" or status != "ok":  # hunt r3, finding 4: an incomplete run never certifies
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


def test_gate_withholds_on_any_non_null_hold():
    # The site suite walks the same values.
    for hold in FIXTURE_DATA["hold_grid"]["withholding"]:
        row = copy.deepcopy(CASES[0]["row"])
        row["publication_hold"] = copy.deepcopy(hold)
        assert attach.publishable_compute_row(row) is False, hold
        assert attach._certification_consistent(row), hold  # the hold, not the certification
    row = copy.deepcopy(CASES[0]["row"])
    row["publication_hold"] = None
    assert attach.publishable_compute_row(row) is True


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
        bill = json.loads(path.read_text(encoding="utf-8"), parse_constant=attach._refuse_constant)
        for index, provision in enumerate(bill.get("provisions", [])):
            if provision.get("compute"):
                yield path.stem, index, provision["compute"]


def test_every_committed_compute_row_is_a_registered_verified_row():
    # r5 review (GG1, TC5): `==` let True stand for 1, and the registry copy was
    # verified, not the bill's own rows. The committed rows are now compared
    # type-strictly and verified themselves.
    seen = list(_bill_rows())
    assert seen, "expected at least the S.3596 compute row"
    for slug, index, rows in seen:
        assert (slug, index) in attach.ROWS, f"{slug}[{index}] compute rows bypass the registry"
        assert attach._json_same(rows, attach.ROWS[(slug, index)]), (
            f"{slug}[{index}] differs from its registry rows — rows reach bills/*.json "
            "only through scripts/tools/attach_compute.py")
        for i, row in enumerate(rows):
            attach._row_shape(f"{slug}[{index}] row {i}", row)
        attach._check_certification_claims(rows)
        attach._verify_against_artifacts(slug, index, rows)


def test_compute_edit_records_chain_to_the_committed_bill():
    # Every hand-reviewed compute edit is recorded. Exactly one record produced
    # the bill as committed and the binding that pins it, and every record is
    # reached from it through the bills each edit started from (a record made
    # while merging main names main's bill under mergedWith), back to a bill a
    # promotion record promoted.
    for slug in sorted({slug for slug, _ in attach.ROWS}):
        folder = ROOT / "bills" / "provenance" / slug
        found = [json.loads(f.read_text(encoding="utf-8")) for f in folder.glob("compute-*.json")]
        assert found and all(r["schemaVersion"] == "thesis_bill_compute_edit_v1" for r in found)
        for r in found:
            assert r["bindingUpdated"]["from"] == r["previousBill"]["sha256"]
        promoted = {json.loads(f.read_text(encoding="utf-8"))["promotedBill"]["sha256"]
                    for f in folder.glob("promotion-*.json")}
        produced = {}
        for r in found:
            assert r["editedBill"]["sha256"] not in produced, "two records produced the same bill"
            produced[r["editedBill"]["sha256"]] = r
        sha = hashlib.sha256((ROOT / "bills" / f"{slug}.json").read_bytes()).hexdigest()
        bindings = json.loads((ROOT / "scripts" / "bill_forecast_bindings.json").read_text(encoding="utf-8"))
        assert sha in produced, "no compute edit record produced the committed bill"
        head = produced[sha]
        assert head["bindingUpdated"]["to"] == sha == bindings["bills"][slug]["artifactSha256"]
        reached, todo = set(), [sha]
        while todo:
            bill = todo.pop()
            if bill in reached:
                continue
            reached.add(bill)
            r = produced[bill]
            for parent in [r["previousBill"]] + ([r["mergedWith"]] if "mergedWith" in r else []):
                if parent["sha256"] in produced:
                    todo.append(parent["sha256"])
                else:
                    assert parent["sha256"] in promoted, f"{parent['sha256']} is neither recorded nor promoted"
        assert reached == set(produced), "a compute edit record is not on the committed bill's history"


@pytest.mark.parametrize("swap", [
    lambda r: r["certification"].__setitem__("certified", 1),
    lambda r: r["reform"]["gov.irs.credits.ctc.refundable.phase_in.threshold"].__setitem__(
        "2026-01-01.2100-12-31", False),
], ids=["certified-as-int", "reform-value-as-bool"])
def test_committed_row_identity_is_type_strict(swap):
    rows = _mutated(swap)
    assert rows == attach.ROWS[KEY]  # Python's == cannot see it
    assert not attach._json_same(rows, attach.ROWS[KEY])


@pytest.mark.parametrize("key", sorted(attach.ROWS), ids=lambda k: f"{k[0]}[{k[1]}]")
def test_registry_rows_verify_against_their_run_artifacts(key):
    rows = attach.ROWS[key]
    attach._check_certification_claims(rows)
    attach._verify_against_artifacts(key[0], key[1], rows)


def test_s3596_row_is_certified_at_exact_runtime_and_held_for_the_bills_text():
    # S.3596 §2 sets the threshold to $1; both archived runs priced $0. A family
    # whose phase-in binds gets up to $0.15 less under $1 ($0.60 against $0.45 at
    # $4 of earnings), so the proxy is not the bill and may not publish.
    (row,) = attach.ROWS[("s3596-119", 0)]
    assert row["publication_hold"] == "reform_mismatch"
    assert not attach.publishable_compute_row(row)
    assert attach._certification_consistent(row)
    statute = attach.STATUTE[("s3596-119", 0)]
    param = "gov.irs.credits.ctc.refundable.phase_in.threshold"
    assert statute == {param: {"2026-01-01.2100-12-31": 1}}
    assert row["reform"] == {param: {"2026-01-01.2100-12-31": 0}}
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
    monkeypatch.setitem(attach.STATUTE, key, attach.STATUTE[("s3596-119", 0)])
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
    assert attach._certification_consistent(rows[0])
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


def _move_first_year(data, rel):
    """Move the sweep's first-year figure, its tax revenue and the total together,
    so the sweep stays internally consistent and only its agreement with the
    economy run breaks."""
    sweep = data["sweep"]
    delta = sweep["years"][0]["budgetary_impact"] * rel
    sweep["years"][0]["budgetary_impact"] += delta
    sweep["years"][0]["tax_revenue_impact"] += delta
    sweep["ten_year_budgetary_impact"] += delta


def _economy_2027_under_2026_row(data, row):
    data["economy"]["year"] = 2027
    data["economy"]["budget"]["budgetary_impact"] = data["sweep"]["years"][1]["budgetary_impact"]
    row["budgetary_impact"] = data["economy"]["budget"]["budgetary_impact"]


def _economy_figure_not_compute_row(data, row):
    budget = data["economy"]["budget"]
    budget["budgetary_impact"] *= 1.00001
    budget["tax_revenue_impact"] = budget["budgetary_impact"] + budget["benefit_spending_impact"]


def _economy_infinite_budget(data, row):
    # Review r3 probe: an `inf` economy figure made every tolerance infinite.
    data["economy"]["budget"]["budgetary_impact"] = math.inf
    data["compute_row"]["budgetary_impact"] = row["budgetary_impact"] = 123.0


def _economy_poverty_of_2027(data, row):
    # Review r3 probe: the 2027 child-poverty rates inside the 2026 economy run,
    # consistent with the compute row and the registry row.
    later = data["sweep"]["years"][1]
    base, reform = later["child_poverty_baseline"], later["child_poverty_reform"]
    change = (reform - base) / base
    data["economy"]["poverty"]["child"] = {"baseline": base, "reform": reform,
                                          "change": reform - base, "pct_change": change}
    data["compute_row"]["poverty_child_pct_change"] = row["poverty_child_pct_change"] = change


def _only(which, change):
    return lambda data, row: change(data[which])


_OTHER_REFORM = {"gov.x": {"2026-01-01.2100-12-31": 1}}

# case: (change to the copied artifacts and the row, the refusal it must hit).
# Pinning the message makes each case exercise its own check, not a later one
# that happens to fire.
CROSS_RUN = {
    # Sol review r2, finding 1: a 2027 economy run under the 2026 compute-row.
    "economy-2027-under-2026-row": (_economy_2027_under_2026_row, r"DRIFT in economy year"),
    "economy-other-reform": (_only("economy", lambda e: e.__setitem__("reform", _OTHER_REFORM)),
                             r"DRIFT in economy reform"),
    "economy-other-dataset": (_only("economy", lambda e: e.__setitem__("dataset", "populace-other-build")),
                              r"DRIFT in economy dataset"),
    "economy-other-core": (_only("economy", lambda e: e.__setitem__("pe_core_version", "3.23.6")),
                           r"DRIFT in economy pe_core_version"),
    "economy-other-engine": (_only("economy", lambda e: e.__setitem__("engine", "local")),
                             r"DRIFT in economy engine"),
    "economy-unmeasured": (_only("economy", lambda e: e.__setitem__("versions_measured_in_container", False)),
                           r"economy artifact does not carry versions measured"),
    "economy-unchecked-validation": (_only("economy", lambda e: e["validation"].__setitem__(
        "checked_existence", False)), r"economy artifact's reform validation did not check"),
    # Hunt r3, finding 4.
    "economy-validation-problems": (_only("economy", lambda e: e["validation"].__setitem__(
        "problems", ["unknown parameter"])), r"economy artifact's reform validation reported problems"),
    "economy-off-version-validation": (_only("economy", lambda e: e["validation"].__setitem__(
        "param_source", "policyengine-us@1.784.3")), r"DRIFT in economy param_source"),
    "economy-figure-not-compute-row": (_economy_figure_not_compute_row,
                                       r"compute-row budgetary_impact .* != economy artifact"),
    "economy-arithmetic": (_only("economy", lambda e: e["budget"].__setitem__(
        "tax_revenue_impact", e["budget"]["tax_revenue_impact"] * 1.00001)),
        r"economy budgetary_impact .* != its tax_revenue_impact - benefit_spending_impact"),
    "economy-infinite-budget": (_economy_infinite_budget, r"economy budgetary_impact inf"),
    "economy-nan-poverty": (_only("economy", lambda e: e["poverty"]["child"].__setitem__(
        "pct_change", math.nan)), r"economy child poverty pct_change nan"),
    "economy-poverty-of-2027": (_economy_poverty_of_2027,
                                r"sweep 2026 child_poverty_baseline .* != economy poverty\.child\.baseline"),
    "economy-nan-gain-share": (_only("economy", lambda e: e["intra_decile"]["all"].__setitem__(
        "gain_more_5pct", math.nan)), r"gain shares are not finite"),
    # The compute-row artifact alone moves: only the one-run reconciliation sees it.
    "compute-row-budget-not-economy": (_only("compute_row", lambda b: b.__setitem__(
        "budgetary_impact", b["budgetary_impact"] * 1.00001)),
        r"compute-row budgetary_impact .* != economy artifact"),
    "compute-row-poverty-not-economy": (_only("compute_row", lambda b: b.__setitem__(
        "poverty_child_pct_change", b["poverty_child_pct_change"] + 1e-6)),
        r"compute-row poverty_child_pct_change .* != economy artifact"),
    # Hunt r3, finding 5: `1 == True` in Python, never in JSON.
    "compute-row-certified-is-1": (_only("compute_row", lambda b: b["certification"].__setitem__(
        "certified", 1)), r"DRIFT in certification"),
    "sweep-other-reform": (_only("sweep", lambda w: w.__setitem__("reform", _OTHER_REFORM)),
                           r"DRIFT in sweep reform"),
    "sweep-unmeasured": (_only("sweep", lambda w: w.__setitem__("versions_measured_in_container", False)),
                         r"sweep artifact does not carry versions measured"),
    "sweep-off-version-validation": (_only("sweep", lambda w: w["validation"].__setitem__(
        "param_source", "policyengine-us@1.784.3")), r"DRIFT in sweep param_source"),
    "sweep-other-certification": (_only("sweep", lambda w: w["certification"].__setitem__(
        "validated_against", "policyengine-us@1.784.3")), r"DRIFT in sweep certification"),
    "sweep-years-shifted": (_only("sweep", _sweep_shift), r"row year 2026 is outside the sweep's"),
    "sweep-nine-years": (_only("sweep", lambda w: w.__setitem__("years", w["years"][:9])),
                         r"are not ten consecutive years"),
    "sweep-total-not-its-years": (_only("sweep", lambda w: w.__setitem__(
        "ten_year_budgetary_impact", w["ten_year_budgetary_impact"] * 1.00001)), r"sweep years re-sum to"),
    "sweep-infinite-total": (_only("sweep", lambda w: w.__setitem__("ten_year_budgetary_impact", math.inf)),
                             r"sweep total inf is not a finite number"),
    "sweep-row-year-not-economy": (lambda data, row: _move_first_year(data, 1e-5),
                                   r"sweep 2026 budgetary_impact .* != economy budget\.budgetary_impact"),
    # Hunt r3, finding 2: the 2027 child-poverty result in the sweep's 2026 entry.
    "sweep-poverty-of-2027": (_only("sweep", lambda w: w["years"][0].__setitem__(
        "child_poverty_reform", w["years"][1]["child_poverty_reform"])),
        r"sweep 2026 child_poverty_reform .* != economy poverty\.child\.reform"),
    "sweep-other-year-arithmetic": (_only("sweep", lambda w: w["years"][3].__setitem__(
        "tax_revenue_impact", w["years"][3]["tax_revenue_impact"] * 1.00001)),
        r"sweep 2029 budgetary_impact .* != its tax_revenue_impact - benefit_spending_impact"),
    "sweep-unrecorded-field": (_only("sweep", lambda w: w["years"][2].__setitem__("note", "x")),
                               r"sweep 2028 entry carries .* not the recorded fields"),
    # r5 review GG8: fields outside the row's year and the tax/benefit pair went unchecked.
    "sweep-other-year-infinite-state-tax": (_only("sweep", lambda w: w["years"][4].__setitem__(
        "state_tax_revenue_impact", math.inf)), r"sweep 2030 carries a field that is not a finite number"),
    "sweep-other-year-boolean-poverty": (_only("sweep", lambda w: w["years"][5].__setitem__(
        "child_poverty_reform", True)), r"sweep 2031 carries a field that is not a finite number"),
    "sweep-other-year-nan-baseline": (_only("sweep", lambda w: w["years"][7].__setitem__(
        "child_poverty_baseline", math.nan)), r"sweep 2033 carries a field that is not a finite number"),
}

KEY = ("s3596-119", 0)


def _ground_copies(monkeypatch, tmp_path, change=None):
    """Copy the committed artifacts (changed by `change`), point GROUNDING at the
    copies, and return the registry rows (changed with them)."""
    (ground,) = attach.GROUNDING[KEY]
    data = {k: json.loads(v.read_text(encoding="utf-8")) for k, v in ground.items()}
    rows = copy.deepcopy(attach.ROWS[KEY])
    if change:
        change(data, rows[0])
    copies = {}
    for k, value in data.items():
        copies[k] = tmp_path / f"{k}.json"
        copies[k].write_text(json.dumps(value), encoding="utf-8")
    monkeypatch.setitem(attach.GROUNDING, KEY, [copies])
    return rows


def test_copied_artifacts_still_verify(monkeypatch, tmp_path):
    rows = _ground_copies(monkeypatch, tmp_path)
    attach._verify_against_artifacts(*KEY, rows)


@pytest.mark.parametrize("case", CROSS_RUN, ids=list(CROSS_RUN))
def test_grounding_refuses_artifacts_of_another_run(monkeypatch, tmp_path, case):
    change, refusal = CROSS_RUN[case]
    rows = _ground_copies(monkeypatch, tmp_path, change)
    with pytest.raises(SystemExit, match=refusal):
        attach._verify_against_artifacts(*KEY, rows)


@pytest.mark.parametrize("field, value, refusal", [
    ("headline", "-$9.9B",
     r"row field 'headline' is neither checked against the run artifacts nor declared prose"),
    ("provision_title", "Another provision", r"DRIFT in provision_title"),
])
def test_a_row_field_outside_the_lists_is_checked_or_refused(monkeypatch, tmp_path, field, value,
                                                              refusal):
    """A field the row gains later is never silently unverified: one the
    compute-row artifact carries must equal it, and any other is refused."""
    rows = _ground_copies(monkeypatch, tmp_path)
    rows[0][field] = value
    with pytest.raises(SystemExit, match=refusal):
        attach._verify_against_artifacts(*KEY, rows)


def test_a_row_field_the_compute_row_carries_attaches_when_equal(monkeypatch, tmp_path):
    rows = _ground_copies(monkeypatch, tmp_path)
    (ground,) = attach.GROUNDING[KEY]
    block = json.loads(ground["compute_row"].read_text(encoding="utf-8"))
    rows[0]["provision_title"] = block["provision_title"]
    attach._verify_against_artifacts(*KEY, rows)


# --------------------------------------------------------------------------- #
# I5's boundary, leaf by leaf: change any single field of the row or of one of  #
# its three artifacts, and the row is refused, unless the field is declared     #
# unchecked here. The declared list is the whole of what the guard leaves open. #
# --------------------------------------------------------------------------- #
_GAIN_SHARES = {"gain_more_5pct", "gain_less_5pct"}
_COMPUTE_ROW_ONLY = {"baseline_policy_id", "reform_policy_id", "caveat", "provision_title",
                     "result_summary"}  # not carried by the registry row, or prose
_SWEEP_OTHER_YEAR_ONLY = {"state_tax_revenue_impact", "child_poverty_baseline", "child_poverty_reform"}


def _unchecked(which, path):
    """Fields neither shown on the page nor recorded by another artifact (or prose)."""
    head = path[0]
    if which == "row":
        return head in attach.ROW_PROSE
    if which == "compute_row":
        return head in _COMPUTE_ROW_ONLY
    if which == "economy":
        if head in ("decile", "inequality"):
            return True
        if head == "intra_decile":
            return not (path[1] == "all" and path[2] in _GAIN_SHARES)
        if head == "poverty":
            return path[1] in ("all", "deep_child")
        if head == "budget":
            return path[1] in ("household_net_income_delta", "baseline_net_income", "households")
        return False
    # The sweep's other years: only their budget arithmetic and the total are checkable.
    return head == "years" and path[1] != 0 and path[2] in _SWEEP_OTHER_YEAR_ONLY


def _unshaped(which, path, value):
    """An unchecked sweep field must still be a finite number: every year entry
    carries only figures, so a string, infinity or NaN refuses wherever it sits."""
    return (which == "sweep" and path[0] == "years" and path[2] in attach.SWEEP_YEAR_FIELDS
            and not attach._is_figure(value))


def _leaves(obj, path=()):
    if isinstance(obj, dict) and obj:
        for key, value in obj.items():
            yield from _leaves(value, path + (key,))
    elif isinstance(obj, list) and obj:
        for index, value in enumerate(obj):
            yield from _leaves(value, path + (index,))
    else:
        yield path, obj


def _variants(value):
    """A different value, a type-confused twin, and (for numbers) inf and NaN.

    The different number clears every tolerance the guard allows: +1,000 is
    beyond float noise (1e-9 relative of a ~$2B figure is ~$2) even where the
    original is 0, and 1% is beyond transcription rounding.
    """
    if isinstance(value, bool):
        return [not value, int(value)]
    if isinstance(value, (int, float)):
        return [value * 1.01 + 1000, str(value), math.inf, math.nan]
    if isinstance(value, str):
        return [value + "x", 1]
    if value is None:
        return [0, "x"]
    if value == []:
        return [["x"]]
    if value == {}:
        return [{"x": 1}]
    raise AssertionError(f"unexpected leaf {value!r}")


def _set(obj, path, value):
    for key in path[:-1]:
        obj = obj[key]
    obj[path[-1]] = value


def test_every_field_is_checked_or_declared_unchecked(monkeypatch, tmp_path, capsys):
    (ground,) = attach.GROUNDING[KEY]
    base = {k: json.loads(v.read_text(encoding="utf-8")) for k, v in ground.items()}
    (row,) = attach.ROWS[KEY]
    paths = {k: tmp_path / f"{k}.json" for k in base}
    monkeypatch.setitem(attach.GROUNDING, KEY, [paths])

    def verdict(data, r):
        for k, value in data.items():
            paths[k].write_text(json.dumps(value), encoding="utf-8")  # NaN/Infinity round-trip
        try:
            attach._verify_against_artifacts(*KEY, [r])
        except SystemExit:
            return "refused"
        return "attached"

    assert verdict(base, row) == "attached"
    wrong, tried = [], 0
    for which in ("row", "compute_row", "economy", "sweep"):
        for path, value in _leaves(row if which == "row" else base[which]):
            for variant in _variants(value):
                data, r = copy.deepcopy((base, row))
                _set(r if which == "row" else data[which], path, variant)
                want = "attached" if _unchecked(which, path) and not _unshaped(which, path, variant) else "refused"
                got = verdict(data, r)
                tried += 1
                if got != want:
                    wrong.append(f"{which}{list(path)} = {variant!r}: {got}, expected {want}")
    capsys.readouterr()
    assert tried > 600, tried
    assert not wrong, "\n".join(wrong[:30])


# --------------------------------------------------------------------------- #
# transcription rounding, pinned on both sides of the stated tolerance          #
# (hunt r3, finding 7: a tenfold looser money tolerance passed every test)      #
# --------------------------------------------------------------------------- #
def _artifact_figures():
    (ground,) = attach.GROUNDING[KEY]
    econ = json.loads(ground["economy"].read_text(encoding="utf-8"))
    sweep = json.loads(ground["sweep"].read_text(encoding="utf-8"))
    shares = econ["intra_decile"]["all"]
    money = lambda v: max(abs(v) * 1e-4, 1e-6)  # the stated rule, not the module's
    return [
        ("budgetary_impact", econ["budget"]["budgetary_impact"], money(econ["budget"]["budgetary_impact"])),
        ("poverty_child_pct_change", econ["poverty"]["child"]["pct_change"],
         money(econ["poverty"]["child"]["pct_change"])),
        ("ten_year_budgetary_impact", sweep["ten_year_budgetary_impact"],
         money(sweep["ten_year_budgetary_impact"])),
        ("beneficiaries_share", shares["gain_more_5pct"] + shares["gain_less_5pct"], 5e-5),
    ]


@pytest.mark.parametrize("field, artifact, tol", _artifact_figures(),
                         ids=[f[0] for f in _artifact_figures()])
def test_transcription_tolerance_is_exactly_as_stated(field, artifact, tol):
    for factor in (0.5, -0.5):
        attach._verify_against_artifacts(*KEY, _mutated(lambda r: r.__setitem__(field, artifact + factor * tol)))
    for factor in (2.0, -2.0):
        with pytest.raises(SystemExit, match=f"DRIFT in {field}"):
            attach._verify_against_artifacts(*KEY, _mutated(
                lambda r: r.__setitem__(field, artifact + factor * tol)))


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
    monkeypatch.setitem(attach.STATUTE, ("x", 0), copy.deepcopy(row["reform"]))
    row["certification"]["certified"] = False
    row["certification"]["warning"] = "UNCERTIFIED PAIRING: test"
    attach.attach("x", 0, [row])
    stored = json.loads((bills / "x.json").read_text())["provisions"][0]["compute"]
    assert stored == [row] and not attach.publishable_compute_row(stored[0])


# --------------------------------------------------------------------------- #
# the bill's text: certification is not enough; the run must price the bill   #
# (Codex twin 2026-12-12 and cloud review 2026-11-30: S.3596 sets $1, the       #
# certified runs priced $0)                                                    #
# --------------------------------------------------------------------------- #
STATUTE = attach.STATUTE[KEY]


def _statutory_row(hold=None):
    row = copy.deepcopy(attach.ROWS[KEY][0])
    row["reform"] = copy.deepcopy(STATUTE)
    row["publication_hold"] = hold
    return row


def test_a_proxy_row_without_its_hold_is_refused():
    rows = _mutated(lambda r: r.pop("publication_hold"))
    assert attach.publishable_compute_row(rows[0])  # it would publish the proxy
    with pytest.raises(SystemExit, match=r"prices reform .* not the bill's"):
        attach._verify_against_artifacts(*KEY, rows)
    with pytest.raises(SystemExit, match=r"prices reform .* not the bill's"):
        attach._verify_against_artifacts(*KEY, _mutated(lambda r: r.__setitem__("publication_hold", None)))


def test_an_uncertified_proxy_needs_its_hold_too():
    # r5 review (SD2, GG3, TC4): the check sat behind `publishable`, so an
    # uncertified proxy attached unheld and would publish once certified.
    row = _statutory_row()
    row["reform"] = copy.deepcopy(REFORM)
    row["certification"]["certified"] = False
    assert not attach.publishable_compute_row(row)
    with pytest.raises(SystemExit, match=r"prices reform .* not the bill's"):
        attach._reform_is_the_bill("row", STATUTE, row)
    row["publication_hold"] = "reform_mismatch"
    attach._reform_is_the_bill("row", STATUTE, row)


@pytest.mark.parametrize("hold", ["under review", "", 1, True, ["reform_mismatch"]])
def test_an_unknown_hold_is_refused(hold):
    rows = _mutated(lambda r: r.__setitem__("publication_hold", hold))
    with pytest.raises(SystemExit, match="is not one of"):
        attach._verify_against_artifacts(*KEY, rows)


def test_a_hold_on_the_bills_own_reform_is_refused():
    with pytest.raises(SystemExit, match="drop the hold"):
        attach._reform_is_the_bill("row", STATUTE, _statutory_row("reform_mismatch"))


def test_the_bills_own_reform_may_publish_and_a_proxy_may_not():
    attach._reform_is_the_bill("row", STATUTE, _statutory_row())
    for reform in ({}, {"gov.irs.credits.ctc.refundable.phase_in.threshold":
                        {"2026-01-01.2100-12-31": 1.5}},
                   {"gov.irs.credits.ctc.refundable.phase_in.threshold":
                        {"2027-01-01.2100-12-31": 1}}):
        row = _statutory_row()
        row["reform"] = reform
        with pytest.raises(SystemExit, match="not the bill's"):
            attach._reform_is_the_bill("row", STATUTE, row)


def test_every_row_needs_a_registered_statute():
    for row in (_statutory_row(), _statutory_row("reform_mismatch")):
        for certified in (True, False):
            row["certification"]["certified"] = certified
            with pytest.raises(SystemExit, match="no statutory reform is registered"):
                attach._reform_is_the_bill("row", None, row)


def test_held_rows_attach_and_are_withheld(tmp_path, monkeypatch, capsys):
    bills = tmp_path / "bills"
    bills.mkdir()
    (bills / "x.json").write_text(json.dumps({"provisions": [{"title": "s"}]}))
    monkeypatch.setattr(attach, "BILLS_DIR", bills)
    monkeypatch.setitem(attach.STATUTE, ("x", 0), copy.deepcopy(STATUTE))
    row = copy.deepcopy(CASES[0]["row"])
    assert row["reform"] == REFORM != STATUTE
    row["publication_hold"] = "reform_mismatch"
    # A hold excuses nothing: a held row that claims certification must still be grounded.
    with pytest.raises(SystemExit, match="no run artifacts ground it"):
        attach.attach("x", 0, [row])
    row["certification"]["certified"] = False
    row["certification"]["warning"] = "UNCERTIFIED PAIRING: test"
    attach.attach("x", 0, [row])
    stored = json.loads((bills / "x.json").read_text())["provisions"][0]["compute"]
    assert stored == [row] and not attach.publishable_compute_row(stored[0])
    assert "publication hold" in capsys.readouterr().err
    certified = copy.deepcopy(CASES[0]["row"])
    certified["publication_hold"] = None
    with pytest.raises(SystemExit, match=r"prices reform .* not the bill's"):
        attach.attach("x", 0, [certified])
    monkeypatch.delitem(attach.STATUTE, ("x", 0))
    with pytest.raises(SystemExit, match="no statutory reform is registered"):
        attach.attach("x", 0, [row])


# --------------------------------------------------------------------------- #
# what a card may show, and what attach may write (r5 review: GG2, GG4, GG7,   #
# TC1): fixed shapes, one identity, finite numbers, strict JSON                #
# --------------------------------------------------------------------------- #
SHAPES = FIXTURE_DATA["shape_grid"]


def test_shapes_match_the_shared_grid():
    # The site suite walks the same grid (compute-card.test.tsx).
    for field in ("model", "pe_us_version", "engine", "dataset"):
        for value in SHAPES[field]["ok"]:
            assert attach._shape_ok(field, value), (field, value)
        for value in SHAPES[field]["bad"]:
            assert not attach._shape_ok(field, value), (field, value)
    for reform in SHAPES["reform"]["ok"]:
        assert attach._is_parameter_reform(reform), reform
    for reform in SHAPES["reform"]["bad"]:
        assert not attach._is_parameter_reform(reform), reform
    for value in (math.nan, math.inf, -math.inf):
        assert not attach._is_parameter_reform({"gov.x.y": {"2026-01-01.2100-12-31": value}})
    # Python's \d matches every Unicode digit; the shapes admit ASCII digits only.
    assert not attach._shape_ok("pe_us_version", "1.764.\u0666")


def _bill_dir(tmp_path, monkeypatch, compute=None, **provision):
    bills = tmp_path / "bills"
    bills.mkdir(exist_ok=True)
    body = {"provisions": [{"title": "s", **provision, **({"compute": compute} if compute else {})}]}
    (bills / "x.json").write_text(json.dumps(body), encoding="utf-8")
    monkeypatch.setattr(attach, "BILLS_DIR", bills)
    monkeypatch.setitem(attach.STATUTE, ("x", 0), copy.deepcopy(STATUTE))
    return bills / "x.json"


def _withheld_row(**changes):
    row = _statutory_row()
    row["certification"]["certified"] = False
    row["certification"]["warning"] = "UNCERTIFIED PAIRING: test"
    row.update(changes)
    return row


@pytest.mark.parametrize("change, refusal", [
    ({"reform": {"budgetary_impact": -1826050568.8}}, "is not a parameter reform"),
    ({"reform": {"gov.irs.credits.ctc.refundable.phase_in.threshold": {
        "2026-01-01.2100-12-31": "-$1.83B"}}}, "is not a parameter reform"),
    ({"model": "policyengine-us -$1.83B"}, "model .* is not in the shape"),
    ({"engine": "modal, 6.5% gain"}, "engine .* is not in the shape"),
    ({"dataset": "populace -$17.1B"}, "dataset .* is not in the shape"),
    ({"pe_us_version": "1.83"}, "pe_us_version .* is not in the shape"),
], ids=["result-as-reform", "text-in-reform", "model", "engine", "dataset", "version"])
def test_attach_refuses_a_row_out_of_shape(tmp_path, monkeypatch, change, refusal):
    path = _bill_dir(tmp_path, monkeypatch)
    before = path.read_bytes()
    with pytest.raises(SystemExit, match=refusal):
        attach.attach("x", 0, [_withheld_row(**change)])
    assert path.read_bytes() == before


def test_attach_refuses_a_non_boolean_certified(tmp_path, monkeypatch):
    path = _bill_dir(tmp_path, monkeypatch)
    row = _withheld_row()
    row["certification"]["certified"] = 0
    with pytest.raises(SystemExit, match="JSON-boolean certified"):
        attach.attach("x", 0, [row])
    assert "compute" not in json.loads(path.read_text())["provisions"][0]


def test_reattach_replaces_a_row_whose_reform_is_spelled_differently(tmp_path, monkeypatch):
    # r5 review GG4: 1.0 and 1 are one JSON number to _json_same but two keys to
    # _row_key, so a reattach kept the old row beside the new one.
    old = _withheld_row()
    old["reform"] = {"gov.irs.credits.ctc.refundable.phase_in.threshold": {"2026-01-01.2100-12-31": 1.0}}
    path = _bill_dir(tmp_path, monkeypatch, compute=[old])
    new = _withheld_row(note="re-run")
    attach.attach("x", 0, [new])
    stored = json.loads(path.read_text())["provisions"][0]["compute"]
    assert stored == [new]
    assert attach._row_key(old) == attach._row_key(new)
    # A boolean is never a number, here as in _json_same.
    flag = _withheld_row(reform={"gov.x.y": {"2026-01-01.2100-12-31": True}})
    assert attach._row_key(flag) != attach._row_key(_withheld_row(reform={"gov.x.y": {"2026-01-01.2100-12-31": 1}}))


def test_attach_verifies_the_rows_it_keeps(tmp_path, monkeypatch):
    # r5 review GG4: only the submitted rows were verified; a retained row that
    # claims certification without grounding now refuses the write.
    kept = _statutory_row()
    kept["year"] = 2027
    path = _bill_dir(tmp_path, monkeypatch, compute=[kept])
    before = path.read_bytes()
    with pytest.raises(SystemExit, match="no run artifacts ground it"):
        attach.attach("x", 0, [_withheld_row()])
    assert path.read_bytes() == before
    unheld_proxy = _withheld_row(reform=copy.deepcopy(REFORM), year=2027)
    path = _bill_dir(tmp_path, monkeypatch, compute=[unheld_proxy])
    with pytest.raises(SystemExit, match=r"prices reform .* not the bill's"):
        attach.attach("x", 0, [_withheld_row()])


@pytest.mark.parametrize("literal, refusal", [
    ("1e309", "carries non-finite numbers"),
    ("-1e309", "carries non-finite numbers"),
    ("NaN", "NaN is not JSON"),
    ("Infinity", "Infinity is not JSON"),
    ("-Infinity", "-Infinity is not JSON"),
])
def test_attach_never_writes_a_non_finite_number(tmp_path, monkeypatch, literal, refusal):
    # r5 review GG7: 1e309 is valid JSON syntax, parses to inf, and was written
    # back as `Infinity`, which the site's loader cannot parse.
    path = _bill_dir(tmp_path, monkeypatch)
    before = path.read_bytes()
    row_file = tmp_path / "row.json"
    row_file.write_text(json.dumps(_withheld_row(budgetary_impact=123.0)).replace("123.0", literal),
                        encoding="utf-8")
    with pytest.raises(SystemExit, match=refusal):
        attach.main(["x", "--row", str(row_file)])
    assert path.read_bytes() == before


def test_attach_writes_nothing_when_the_bill_would_not_serialize(tmp_path, monkeypatch):
    path = _bill_dir(tmp_path, monkeypatch)
    path.write_text(path.read_text().replace('"title": "s"', '"title": "s", "weight": 1e309'))
    before = path.read_bytes()
    with pytest.raises(SystemExit, match="would not serialize as strict JSON"):
        attach.attach("x", 0, [_withheld_row()])
    assert path.read_bytes() == before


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
    for key, package, other in (("pe_us_version", "MODEL_PACKAGE", "CORE_PACKAGE"),
                                ("pe_core_version", "CORE_PACKAGE", "MODEL_PACKAGE")):
        names = {n.id for n in ast.walk(fields[key]) if isinstance(n, ast.Name)}
        assert "stack" in names and not names & {"PE_US", "PE_CORE"}, key
        # Review r3 probe: reporting the model's version as the core's passed.
        attrs = {n.attr for n in ast.walk(fields[key]) if isinstance(n, ast.Attribute)}
        assert package in attrs and other not in attrs, key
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
    # Each recording entrypoint passes the run it asked for, so a result for
    # another reform or year cannot be recorded under the requested one.
    for name in ("_record", "sweep"):
        calls = [c for c in _calls(_function(name)) if _call_name(c) == "_measured"]
        assert calls and all(len(c.args) == 3 for c in calls), name


_DRIVER_CONSTANTS = {"BUILD_P", "STRONGER_START", "ARCHIVED_PROXY", "ARCHIVED_ECONOMY",
                     "STATUTORY_ECONOMY", "STATUTORY_ROW"}


def _driver_constant(name):
    (node,) = [n for n in DRIVER.body if isinstance(n, ast.Assign)
               and any(getattr(t, "id", None) == name for t in n.targets)]
    return ast.literal_eval(node.value)


def _driver(*names, **namespace):
    """Run the driver's own local functions (and its plain constants, unless the
    test supplies them) without Modal: the decorators are dropped, the rest is
    the file's code."""
    consts = _DRIVER_CONSTANTS - set(namespace)
    wanted = [copy.deepcopy(n) for n in DRIVER.body
              if (isinstance(n, ast.FunctionDef) and n.name in names)
              or (isinstance(n, ast.Assign) and any(getattr(t, "id", None) in consts for t in n.targets))]
    for node in wanted:
        if isinstance(node, ast.FunctionDef):
            node.decorator_list = []
    ns = {"json": json, **namespace}
    exec(compile(ast.Module(body=wanted, type_ignores=[]), "modal_economy.py", "exec"), ns)
    return ns


def _committed_economy():
    (ground,) = attach.GROUNDING[KEY]
    return json.loads(ground["economy"].read_text(encoding="utf-8"))


@pytest.mark.parametrize("change, refusal", [
    (lambda r: r.__setitem__("reform", {"gov.x": {"2026-01-01.2100-12-31": 1}}), r"for reform .* not the requested"),
    (lambda r: r.__setitem__("year", 2027), r"for year 2027, not the requested 2026"),
    (lambda r: r.__setitem__("dataset", "populace-other-build"), r"for dataset 'populace-other-build'"),
    (lambda r: r["validation"].__setitem__("problems", ["unknown parameter"]), r"reported problems"),
    (lambda r: r.__setitem__("versions_measured_in_container", False), r"in-container version measurement"),
], ids=["other-reform", "other-year", "other-dataset", "validation-problems", "unmeasured"])
def test_driver_records_only_the_run_it_asked_for(change, refusal):
    measured = _driver("_measured")["_measured"]
    econ = _committed_economy()
    assert measured(copy.deepcopy(econ), REFORM, 2026) == (
        "1.764.6", "3.26.11", "policyengine-us@1.764.6", True)
    result = copy.deepcopy(econ)
    change(result)
    with pytest.raises(SystemExit, match=refusal):
        measured(result, REFORM, 2026)


def test_sweep_refuses_a_container_result_for_another_reform(monkeypatch, tmp_path):
    # Review r3 probe: one container returned another reform's 2027 result and the
    # sweep recorded it under the requested reform.
    from types import SimpleNamespace

    monkeypatch.setattr(pe, "certified_stack", lambda build=None:
                        {"policyengine-us": "1.764.6", "policyengine-core": "3.26.11"})
    econ = _committed_economy()

    def results(reform_for_2027):
        out = []
        for year in range(2026, 2036):
            r = copy.deepcopy(econ)
            r["year"] = year
            out.append(r)
        out[1]["reform"] = reform_for_2027
        return out

    (tmp_path / _driver_constant("ARCHIVED_ECONOMY")).write_text(json.dumps(econ), encoding="utf-8")
    for reform_2027, refuses in ((REFORM, False), ({"gov.x": {"2026-01-01.2100-12-31": 1}}, True)):
        responses = [copy.deepcopy(econ)] + results(reform_2027)  # the archive re-run first
        ns = _driver("_measured", "_reproduces_archive", "sweep", _wrapper=lambda: pe,
                     _preflight=lambda *a: None, _out_dir=lambda: tmp_path,
                     economy=SimpleNamespace(map=lambda *a: iter(responses)),
                     STRONGER_START=REFORM, print=lambda *a, **k: None)
        if refuses:
            with pytest.raises(SystemExit, match="not the requested"):
                ns["sweep"]()
        else:
            ns["sweep"]()
            assert (tmp_path / "buildP-statutory-sweep-2026-2035.json").exists()


# --------------------------------------------------------------------------- #
# the driver prices the bill as written, and records nothing from an image    #
# that does not reproduce the archived run (1.764.6 is built from its source  #
# commit with unpinned dependencies; PyPI no longer serves it)                #
# --------------------------------------------------------------------------- #
def test_driver_prices_the_bills_text_and_keeps_the_archived_proxy_apart():
    assert _driver_constant("STRONGER_START") == attach.STATUTE[KEY]
    (row,) = attach.ROWS[KEY]
    assert _driver_constant("ARCHIVED_PROXY") == row["reform"] != attach.STATUTE[KEY]
    (ground,) = attach.GROUNDING[KEY]
    assert _driver_constant("ARCHIVED_ECONOMY") == ground["economy"].name
    archived = {p.name for p in ground.values()}
    outputs = {_driver_constant("STATUTORY_ECONOMY"), _driver_constant("STATUTORY_ROW"),
               "buildP-statutory-sweep-2026-2035.json"}
    assert not outputs & archived
    def rendered(node):  # an f-string filename, with the sweep's default window
        if isinstance(node, ast.Constant):
            return node.value if isinstance(node.value, str) else ""
        return "".join(v.value if isinstance(v, ast.Constant)
                       else {"start": "2026", "end": "2035"}.get(getattr(v.value, "id", None), "?")
                       for v in node.values)

    written = {rendered(n) for fn in ("main", "sweep") for n in ast.walk(_function(fn))
               if isinstance(n, (ast.Constant, ast.JoinedStr))}
    assert "buildP-statutory-sweep-2026-2035.json" in written
    assert not written & archived, written & archived


@pytest.mark.parametrize("change", [
    lambda r: r["budget"].__setitem__("budgetary_impact", r["budget"]["budgetary_impact"] + 0.01),
    lambda r: r["poverty"]["child"].__setitem__("pct_change", math.nextafter(r["poverty"]["child"]["pct_change"], math.inf)),
    lambda r: r.__setitem__("year", float(r["year"])),
    lambda r: r.__setitem__("pe_us_version", "1.764.7"),
    lambda r: r.__setitem__("extra", None),
    lambda r: r.pop("inequality"),
    lambda r: r["validation"].__setitem__("checked_existence", 1),
], ids=["cent", "ulp", "int-to-float", "version", "added-field", "dropped-field", "bool-to-int"])
def test_an_image_that_does_not_reproduce_the_archive_records_nothing(tmp_path, change):
    from types import SimpleNamespace

    econ = _committed_economy()
    (tmp_path / _driver_constant("ARCHIVED_ECONOMY")).write_text(json.dumps(econ), encoding="utf-8")
    statutory = copy.deepcopy(econ)
    statutory["reform"] = attach.STATUTE[KEY]
    recorded = []

    def run(proxy):
        ns = _driver("_measured", "_reproduces_archive", "main", _wrapper=lambda: pe, _preflight=lambda *a: None,
                     _out_dir=lambda: tmp_path, print=lambda *a, **k: None,
                     economy=SimpleNamespace(map=lambda *a: iter([proxy, copy.deepcopy(statutory)])),
                     _record=lambda _pe, result, _p, reform, year: recorded.append((reform, year)) or {})
        ns["main"]()

    bad = copy.deepcopy(econ)
    change(bad)
    with pytest.raises(SystemExit, match="does not reproduce the archived run"):
        run(bad)
    assert recorded == [] and sorted(p.name for p in tmp_path.iterdir()) == ["buildP-economy-2026.json"]
    run(copy.deepcopy(econ))
    assert recorded == [(attach.STATUTE[KEY], 2026)]
    assert (tmp_path / "buildP-statutory-economy-2026.json").exists()
    assert (tmp_path / "compute-row-statutory-2026.json").exists()

    # The sweep repeats the archived run in its own batch and records nothing either.
    years = []
    for year in range(2026, 2036):
        entry = copy.deepcopy(statutory)
        entry["year"] = year
        years.append(entry)
    ns = _driver("_measured", "_reproduces_archive", "sweep", _wrapper=lambda: pe,
                 _preflight=lambda *a: None, _out_dir=lambda: tmp_path, print=lambda *a, **k: None,
                 economy=SimpleNamespace(map=lambda *a: iter([copy.deepcopy(bad)] + years)))
    with pytest.raises(SystemExit, match="does not reproduce the archived run"):
        ns["sweep"]()
    assert not (tmp_path / "buildP-statutory-sweep-2026-2035.json").exists()


def test_a_perfect_reproduction_with_integer_decile_keys_passes():
    # r5 review (SD1, TC2): the container returns int decile keys; the archive,
    # read from JSON, has "1".."10". A perfect reproduction must pass.
    check = _driver("_reproduces_archive")["_reproduces_archive"]
    archived = _committed_economy()
    native = copy.deepcopy(archived)
    for table in ("average", "relative"):
        native["decile"][table] = {int(k): v for k, v in native["decile"][table].items()}
    assert list(native["decile"]["average"])[:2] == [1, 2]
    check(native, archived)
    native["decile"]["average"][10] = math.nextafter(native["decile"]["average"][10], math.inf)
    with pytest.raises(SystemExit, match=r"decile\.average\.10"):
        check(native, archived)


def test_driver_refuses_unchecked_existence():
    # r5 review SD6: checked_existence False passed _measured.
    measured = _driver("_measured")["_measured"]
    for value in (False, None, 1):
        result = _committed_economy()
        result["validation"]["checked_existence"] = value
        with pytest.raises(SystemExit, match="did not check parameter existence"):
            measured(result, REFORM, 2026)


@pytest.mark.parametrize("entrypoint", ["main", "sweep"])
def test_the_bills_run_must_share_the_reproduced_runs_stack(monkeypatch, tmp_path, entrypoint):
    # r5 review SD6: the reproduction vouches for the image only if the bill's
    # run measured the same stack and validation.
    from types import SimpleNamespace

    monkeypatch.setattr(pe, "certified_stack", lambda build=None:
                        {"policyengine-us": "1.764.6", "policyengine-core": "3.26.11"})

    econ = _committed_economy()
    (tmp_path / _driver_constant("ARCHIVED_ECONOMY")).write_text(json.dumps(econ), encoding="utf-8")

    def statutory(year, source="policyengine-us@1.764.6"):
        r = copy.deepcopy(econ)
        r["reform"], r["year"] = copy.deepcopy(attach.STATUTE[KEY]), year
        r["validation"]["param_source"] = source
        return r

    years = range(2026, 2027) if entrypoint == "main" else range(2026, 2036)
    same, other = "policyengine-us@1.764.6", "policyengine-us@1.764.7"
    cases = [
        ({y: same for y in years}, False),
        # Every bill-run container agrees with the others but not with the
        # reproduced archive run: only joining the reproduction's stack sees it.
        ({y: other for y in years}, True),
        # One container differs from the rest.
        ({y: other if y == 2026 else same for y in years}, True),
    ]
    for sources, refuses in cases:
        responses = [copy.deepcopy(econ)] + [statutory(y, sources[y]) for y in years]
        ns = _driver("_measured", "_reproduces_archive", entrypoint, _wrapper=lambda: pe,
                     _preflight=lambda *a: None, _out_dir=lambda: tmp_path, print=lambda *a, **k: None,
                     economy=SimpleNamespace(map=lambda *a: iter(list(responses))),
                     _record=lambda *a: {})
        if refuses:
            with pytest.raises(SystemExit, match="measured different stacks|disagree on their measured stack"):
                ns[entrypoint]()
        else:
            ns[entrypoint]()


def test_economy_prices_and_validates_the_reform_it_was_given():
    # r5 review TC11: a mutant building Reform.from_dict(ARCHIVED_PROXY) survived.
    fn = _function("economy")
    assert [a.arg for a in fn.args.args] == ["reform", "year"]
    for name in ("validate_reform", "from_dict"):
        calls = [c for c in _calls(fn) if _call_name(c) == name]
        assert calls, name
        for call in calls:
            assert isinstance(call.args[0], ast.Name) and call.args[0].id == "reform", ast.unparse(call)
    assert not [n for n in ast.walk(fn) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
                and n.id in {"reform", "year"}]
    used = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)}
    assert not used & {"STRONGER_START", "ARCHIVED_PROXY"}

