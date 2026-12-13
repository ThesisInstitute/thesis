"""Attach an audited PolicyEngine compute row to a bill.json provision.

The compute block is the #45 leg of the bill.json contract (plan #43): model
runs attached to the provisions they price. Extraction regens (ingest_bill.py)
rewrite bills/<slug>.json WITHOUT compute rows — re-run this after any regen to
re-attach them. Idempotent: matching rows (same model+reform+year+dataset) are
replaced in place, never duplicated.

Usage:
    python scripts/tools/attach_compute.py <slug> [--provision 0] [--row path.json]

Without --row, uses the row registry below (checked in next to the runs that
produced it). Row provenance should come from the audited call path
(scripts/tools/policyengine.py compute_block / modal_economy.py output).

Certification is never typed here: a row that claims `certified: true` must be
grounded in GROUNDING by the artifacts of the run that produced it, and those
artifacts must be one run, not a pairing of runs, reforms or years.
_verify_row lists the checks: type-strict identity fields equal to the
compute-row artifact; finite figures; the economy artifact's own arithmetic;
the sweep's entry for the row's year equal to the economy artifact field by
field; and each figure the card shows within transcription rounding. Every
row field is checked or declared prose (ROW_PROSE: result_summary, note,
source); any other field refuses. Every submitted row is checked, not just the
first. A row whose certification is not certified may still attach without
grounding (the page lists it with a reason and withholds every figure —
POLICYENGINE.md §0.2), but a row that claims `certified: true` without
grounded, consistent provenance is refused.

Certification does not make a row publishable for its bill: the run must also
price the bill's own reform, registered in STATUTE. Every row's provision must
have a STATUTE entry, and a row carries `publication_hold: "reform_mismatch"`
exactly when its reform is not that entry, certified or not; the page withholds
any held row. Any other hold value is refused.

Every row, grounded or not, must also have the shapes the page renders (a
parameter reform; provenance identifiers with no spaces or figure signs), a
JSON-boolean `certified`, and finite numbers throughout. The whole provision
list is verified as it will be written, retained rows included, and the file is
written only after it serializes as strict JSON.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path

BILLS_DIR = Path(__file__).resolve().parents[2] / "bills"

# Registry of audited compute rows, keyed by (slug, provision index).
# S.3596 row: build-P run on Modal, re-run 2026-10-22 with versions measured
# in-container and the reform validated there (the 2026-07-31 run's figures,
# reproduced exactly, could not prove either) — full artifacts in
# bills/stronger-start-working-families-act/. `certification` is copied verbatim
# from compute-row-2026.json (pe.compute_block output); the drift guard below
# refuses any other value. Both runs priced a $0 threshold where S.3596 sets $1
# (see STATUTE), so the row is held and the page withholds its figures until a
# run of the bill's own reform replaces it.
ROWS: dict[tuple[str, int], list[dict]] = {
    ("s3596-119", 0): [
        {
            "model": "policyengine-us",
            "reform": {
                "gov.irs.credits.ctc.refundable.phase_in.threshold": {
                    "2026-01-01.2100-12-31": 0
                }
            },
            "result_summary": (
                "Gains concentrate in the lowest income deciles (decile 1 averages "
                "+$32/yr vs +$0.30 for decile 10); Gini falls 0.02%. The annual cost "
                "peaks at $1.86B (2027) and falls to $1.52B by 2035 as earnings growth "
                "lifts families past the old $2,500 floor. State income-tax revenue "
                "falls about $0.35M per year — itemized separately and excluded from "
                "the federal figures above."
            ),
            "engine": "modal",
            "pe_us_version": "1.764.6",
            "pe_core_version": "3.26.11",
            "dataset": "populace-us-2024-buildp-sparse-rmloss100-cae8640-20260728T011454Z",
            "param_source": "policyengine-us@1.764.6",
            "certification": {
                "build": "populace-us-2024-buildp-sparse-rmloss100-cae8640-20260728T011454Z",
                "certified_model_version": "1.764.6",
                "running_model_version": "1.764.6",
                "certified_core_version": "3.26.11",
                "running_core_version": "3.26.11",
                "validated_against": "policyengine-us@1.764.6",
                "certified": True,
                "warning": None,
            },
            "year": 2026,
            "region": "us",
            "status": "ok",
            "publication_hold": "reform_mismatch",
            "budgetary_impact": -1826050568.80,
            "ten_year_budgetary_impact": -17069142980.93,
            "ten_year_window": "2026-2035",
            "poverty_child_pct_change": -0.0115527,
            "beneficiaries_share": 0.0648,
            "note": (
                "Static microsim, one evidence stream with its own error bars. "
                "Anchors: PolicyEngine -$1.6B/yr on an older data build; Tax Policy "
                "Center ~$1.0B/yr."
            ),
            "source": (
                "Audited call path scripts/tools/policyengine.py per POLICYENGINE.md; "
                "run scripts/tools/modal_economy.py 2026-10-22 on the certified stack, "
                "versions measured and reform validated in the container (reproduces "
                "the 2026-07-31 run exactly); full artifacts "
                "bills/stronger-start-working-families-act/buildP-economy-2026.json "
                "and buildP-sweep-2026-2035.json (sum-checked; PRs #64, #392)."
            ),
        }
    ],
}


# Run artifacts that ground compute rows, one entry per run, keyed by the
# provision it prices. A row is grounded by the entry whose compute-row artifact
# has the row's identity (model, reform, year, dataset). attach VERIFIES every
# grounded row against its artifacts and dies loudly on drift — a
# hand-transcribed number that no longer matches its source run must never ship
# silently (that is how the published -$1.6B went stale) — and REFUSES a row
# that claims certification with no grounding at all.
ARTIFACT_DIR = BILLS_DIR / "stronger-start-working-families-act"
GROUNDING: dict[tuple[str, int], list[dict[str, Path]]] = {
    ("s3596-119", 0): [
        {
            "economy": ARTIFACT_DIR / "buildP-economy-2026.json",
            "sweep": ARTIFACT_DIR / "buildP-sweep-2026-2035.json",
            "compute_row": ARTIFACT_DIR / "compute-row-2026.json",
        },
    ],
}


# The reform each provision's bill text encodes, as PolicyEngine parameters. A
# row may attach only to a provision registered here, and carries
# publication_hold "reform_mismatch" exactly when its reform is not this one
# (a proxy), whether or not it is certified; the hold withholds its figures
# (POLICYENGINE.md §0.2).
#   S.3596 §2: strikes "$3,000" in IRC §24(d)(1)(B)(i) and inserts "$1", and
#   strikes the §24(h)(6) override that sets $2,500, for taxable years
#   beginning after 2025, so the refundable phase-in threshold is $1, not $0.
STATUTE: dict[tuple[str, int], dict] = {
    ("s3596-119", 0): {
        "gov.irs.credits.ctc.refundable.phase_in.threshold": {"2026-01-01.2100-12-31": 1},
    },
}
PUBLICATION_HOLDS = ("reform_mismatch",)


def publishable_compute_row(row: dict) -> bool:
    """POLICYENGINE.md §0.2 gate: may a page publish this row's figures? Python
    mirror of site/src/lib/compute-publishability.ts (isPublishableCompute); both
    are pinned to tests/fixtures/compute_publishability_cases.json. Fail-closed:
    the certification must be certified AND agree with the row it certifies.
    Every provenance field it compares must be a JSON string: numbers and
    booleans compare and format differently in Python and JavaScript (1.0 vs 1,
    True == 1), so admitting them would let the two gates disagree. Any
    non-null `publication_hold` withholds: certification says the run is the
    certified model on its build, not that its reform is the bill's text. A
    reform that is not a parameter reform withholds too."""
    if row.get("publication_hold") is not None:
        return False
    if not _is_parameter_reform(row.get("reform")):
        return False
    return _certification_consistent(row)


# What a card may show from a record: the shapes of
# site/src/lib/compute-publishability.ts (shaped, isParameterReform), pinned
# to the fixture's shape_grid. No shape admits a space, "$", "%", "−" or a
# decimal point outside a version number. [0-9], not \d, which in Python
# matches every Unicode digit.
SHAPES = {
    "model": re.compile(r"[a-z]+(?:-[a-z]+)*"),
    "pe_us_version": re.compile(r"[0-9]+\.[0-9]+\.[0-9]+"),
    "engine": re.compile(r"[a-z]+(?:[-_][a-z]+)*"),
    "dataset": re.compile(r"[A-Za-z0-9]+(?:[_-][A-Za-z0-9]+)*"),
}
PARAMETER_PATH = re.compile(r"[a-z_][a-z0-9_]*(?:\.[a-z0-9_]+|\[[0-9]+\])+")
PERIOD = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\.[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _shape_ok(field: str, value) -> bool:
    return isinstance(value, str) and SHAPES[field].fullmatch(value) is not None


def _is_parameter_reform(reform) -> bool:
    """A non-empty object from parameter paths to non-empty objects from date
    periods to a finite number or a boolean, as isParameterReform."""
    if not isinstance(reform, dict) or not reform:
        return False
    for path, periods in reform.items():
        if not (isinstance(path, str) and PARAMETER_PATH.fullmatch(path)):
            return False
        if not isinstance(periods, dict) or not periods:
            return False
        for period, value in periods.items():
            if not (isinstance(period, str) and PERIOD.fullmatch(period)):
                return False
            if not (isinstance(value, bool) or _is_figure(value)):
                return False
    return True


def _certification_consistent(row: dict) -> bool:
    """The certification is certified and agrees with the row it certifies.
    A held row may be consistent; it still does not publish."""
    c = row.get("certification")
    if not isinstance(c, dict) or c.get("certified") is not True:
        return False
    if row.get("status") != "ok":
        return False
    dataset = row.get("dataset")
    if not _nonempty_str(dataset) or c.get("build") != dataset:
        return False
    running = c.get("running_model_version")
    if not _nonempty_str(running) or running != row.get("pe_us_version"):
        return False
    if c.get("certified_model_version") != running:
        return False
    if c.get("validated_against") != f"policyengine-us@{running}":
        return False
    if row.get("param_source") is not None and row.get("param_source") != c.get("validated_against"):
        return False
    certified_core = c.get("certified_core_version")
    if certified_core is not None:
        if not _nonempty_str(certified_core):
            return False
        if c.get("running_core_version") != certified_core:
            return False
        if row.get("pe_core_version") != certified_core:
            return False
    else:
        # No core pin to meet, but two measurements of one run must still agree.
        running_core, row_core = c.get("running_core_version"), row.get("pe_core_version")
        if running_core is not None or row_core is not None:
            if not _nonempty_str(running_core) or row_core != running_core:
                return False
    return c.get("warning") is None


def _nonempty_str(value) -> bool:
    return isinstance(value, str) and value != ""


def _json_same(a, b) -> bool:
    """Type-strict JSON equality for identity fields. A boolean is never a number
    (`True == 1` in Python, never in JSON or the page's gate); int and float are
    one JSON number type; NaN equals nothing; objects compare key for key and
    arrays in order."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a is b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_json_same(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_json_same(x, y) for x, y in zip(a, b))
    return type(a) is type(b) and a == b


def _drift(name: str, registry_val, artifact_val) -> None:
    if not _json_same(registry_val, artifact_val):
        raise SystemExit(f"DRIFT in {name}: registry {registry_val!r} != artifact {artifact_val!r} "
                         "— re-transcribe from the run artifact before attaching")


def _claims_certification(row: dict) -> bool:
    cert = row.get("certification")
    return isinstance(cert, dict) and cert.get("certified") is True


def _grounding_for(slug: str, provision_index: int, row: dict) -> dict[str, Path] | None:
    """The run artifacts that produced `row`: the GROUNDING entry whose
    compute-row artifact carries the row's identity."""
    for ground in GROUNDING.get((slug, provision_index), []):
        block_path = ground["compute_row"]
        if block_path.exists():
            block = json.loads(block_path.read_text(encoding="utf-8"))
            if _row_key(block) == _row_key(row):
                return ground
    return None


def _is_figure(value) -> bool:
    """A figure is a finite JSON number: never a boolean, infinity or NaN (an
    `inf` artifact figure would otherwise make every tolerance infinite)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _close(name: str, registry_val, artifact_val, tol: float) -> str:
    if not _is_figure(artifact_val):
        raise SystemExit(f"REFUSED: artifact {name} {artifact_val!r} is not a finite number")
    if not _is_figure(registry_val):
        raise SystemExit(f"DRIFT in {name}: registry {registry_val!r} is not a finite number")
    if not abs(registry_val - artifact_val) <= tol:
        raise SystemExit(f"DRIFT in {name}: registry {registry_val} != artifact {artifact_val} "
                         "— re-transcribe from the run artifact before attaching")
    return name


def _money_tol(artifact_val: float) -> float:
    """Registry figures are transcriptions of artifact figures, so rounded."""
    return max(abs(artifact_val) * 1e-4, 1e-6)


SHARE_TOL = 5e-5  # absolute, for shares transcribed to four decimals


def _same_run_tol(artifact_val: float) -> float:
    """Artifacts of one run agree to float noise across containers, far tighter
    than transcription rounding (the committed S.3596 artifacts agree exactly)."""
    return max(abs(artifact_val) * 1e-9, 1e-9)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise SystemExit(f"REFUSED: {message}")


def _one_run(label: str, left: str, a, right: str, b) -> None:
    """Two artifacts' copies of one figure of one run agree to float noise. Both
    absent (None, as for a zero-baseline percentage) agree; a non-finite number
    never does."""
    if a is None and b is None:
        return
    _require(_is_figure(a) and _is_figure(b) and abs(a - b) <= _same_run_tol(b),
             f"{label} {left} {a!r} != {right} {b!r} — the artifacts are not one run")


def _dig(obj, path: tuple):
    for key in path:
        obj = obj.get(key) if isinstance(obj, dict) else None
    return obj


def _measured_run(label: str, name: str, artifact: dict, row: dict) -> None:
    """An economy or sweep artifact is admissible only as a run of THIS row:
    same dataset, reform, engine and measured versions, validated in the
    container against the model that ran, with no validation problems."""
    for key in ("dataset", "reform", "engine", "pe_us_version", "pe_core_version"):
        _drift(f"{name} {key}", row.get(key), artifact.get(key))
    validation = artifact.get("validation")
    validation = validation if isinstance(validation, dict) else {}
    _drift(f"{name} param_source", row.get("param_source"), validation.get("param_source"))
    _require(artifact.get("versions_measured_in_container") is True,
             f"{label} {name} artifact does not carry versions measured in the container")
    _require(validation.get("checked_existence") is True,
             f"{label} {name} artifact's reform validation did not check parameter existence")
    # The October sweep records no `problems` list; when one is recorded it must be empty.
    _require("problems" not in validation or _json_same(validation["problems"], []),
             f"{label} {name} artifact's reform validation reported problems "
             f"{validation.get('problems')!r}")


def _economy_consistent(label: str, econ: dict) -> None:
    """The economy artifact's own arithmetic, as the driver computes it: the
    budgetary impact is tax revenue less benefit spending, and the child-poverty
    change and percentage follow from its baseline and reform rates."""
    budget = econ.get("budget") if isinstance(econ.get("budget"), dict) else {}
    tax, benefit = budget.get("tax_revenue_impact"), budget.get("benefit_spending_impact")
    _require(_is_figure(tax) and _is_figure(benefit),
             f"{label} economy tax and benefit impacts are not finite numbers")
    _one_run(label, "economy budgetary_impact", budget.get("budgetary_impact"),
             "its tax_revenue_impact - benefit_spending_impact", tax - benefit)
    child = _dig(econ, ("poverty", "child"))
    child = child if isinstance(child, dict) else {}
    base, reform = child.get("baseline"), child.get("reform")
    _require(_is_figure(base) and _is_figure(reform),
             f"{label} economy child poverty rates are not finite numbers")
    _one_run(label, "economy child poverty change", child.get("change"),
             "its reform - baseline", reform - base)
    _one_run(label, "economy child poverty pct_change", child.get("pct_change"),
             "its change / baseline", (reform - base) / base if base else None)


# A sweep year entry, field by field, and where the economy artifact of the same
# year records the same quantity. The entry must carry exactly these fields, so
# a field added later cannot ride along unchecked.
SWEEP_YEAR_FIELDS = {
    "budgetary_impact": ("budget", "budgetary_impact"),
    "tax_revenue_impact": ("budget", "tax_revenue_impact"),
    "benefit_spending_impact": ("budget", "benefit_spending_impact"),
    "state_tax_revenue_impact": ("budget", "state_tax_revenue_impact"),
    "child_poverty_baseline": ("poverty", "child", "baseline"),
    "child_poverty_reform": ("poverty", "child", "reform"),
}

# What a grounded row's fields are checked against. Every field the row carries
# must be in exactly one of these; any other field refuses, so a new field is
# never silently unverified.
ROW_FROM_ECONOMY = ("budgetary_impact", "poverty_child_pct_change", "beneficiaries_share")
ROW_FROM_SWEEP = ("ten_year_budgetary_impact", "ten_year_window")
ROW_PROSE = ("result_summary", "note", "source")  # shown as written; not machine-checked
ROW_POLICY = ("publication_hold",)  # checked against STATUTE by _reform_is_the_bill
ROW_IDENTITY = ("model", "dataset", "pe_us_version", "pe_core_version", "param_source", "engine",
                "reform", "year", "region", "status", "certification")  # must equal the compute row


def _verify_row(label: str, row: dict, ground: dict[str, Path]) -> list[str]:
    """Verify one grounded row against ONE run's artifacts. What it guards
    against: a row drifting from its run (a hand edit, a stale transcription)
    and artifacts of different runs paired as one (another reform, data, stack,
    validation, certification or year). What it cannot detect: all three
    artifacts edited consistently, since they are the only record of the run.

      1. Every row field is checked against the compute-row artifact
         (ROW_IDENTITY and any other field both carry, type-strict), against
         the economy or sweep artifact (ROW_FROM_ECONOMY, ROW_FROM_SWEEP), or
         is prose (ROW_PROSE, not machine-checked). Any other field refuses.
      2. The economy artifact is that run: same identity and year, measured
         stack, clean in-container validation, internally consistent, and its
         figures equal the compute-row artifact's to float noise.
      3. The sweep, when the row shows a ten-year figure or window, prices the
         same reform on the same data and stack with the row's certification,
         covers ten consecutive years including the row's, each year's
         budgetary impact is its tax revenue less benefit spending, the years
         re-sum to its total, and its entry for the row's year equals the
         economy artifact field by field.
      4. Every figure is a finite number, and each figure the card shows
         matches its artifact within transcription rounding (money 1e-4
         relative; shares 5e-5 absolute)."""
    econ_path, sweep_path, block_path = ground["economy"], ground["sweep"], ground["compute_row"]
    needs_sweep = any(row.get(k) is not None for k in ROW_FROM_SWEEP)
    required = [econ_path, block_path] + ([sweep_path] if needs_sweep else [])
    missing = [p.name for p in required if not p.exists()]
    if missing:
        raise SystemExit(f"REFUSED: {label} run artifacts missing: {', '.join(missing)}")
    verified: list[str] = []

    # 1. The compute-row artifact: pe.compute_block's own output for the run.
    block = json.loads(block_path.read_text(encoding="utf-8"))
    checked_elsewhere = set(ROW_FROM_ECONOMY) | set(ROW_FROM_SWEEP) | set(ROW_PROSE) | set(ROW_POLICY)
    for key in ROW_IDENTITY:
        _drift(key, row.get(key), block.get(key))
    for key in row:
        if key in ROW_IDENTITY or key in checked_elsewhere:
            continue
        _require(key in block, f"{label} row field {key!r} is neither checked against the run "
                 "artifacts nor declared prose")
        _drift(key, row[key], block[key])

    # 2. The economy artifact must be that run, for that year.
    econ = json.loads(econ_path.read_text(encoding="utf-8"))
    _measured_run(label, "economy", econ, row)
    _drift("economy year", row.get("year"), econ.get("year"))
    _economy_consistent(label, econ)
    econ_budget = _dig(econ, ("budget", "budgetary_impact"))
    econ_poverty = _dig(econ, ("poverty", "child", "pct_change"))
    _one_run(label, "compute-row budgetary_impact", block.get("budgetary_impact"),
             "economy artifact", econ_budget)
    _one_run(label, "compute-row poverty_child_pct_change", block.get("poverty_child_pct_change"),
             "economy artifact", econ_poverty)

    # 4a. Single-year figures, as transcribed.
    if row.get("budgetary_impact") is not None:
        verified.append(_close("budgetary_impact", row["budgetary_impact"], econ_budget,
                               _money_tol(econ_budget) if _is_figure(econ_budget) else 0.0))
    if row.get("poverty_child_pct_change") is not None:
        verified.append(_close("poverty_child_pct_change", row["poverty_child_pct_change"],
                               econ_poverty,
                               _money_tol(econ_poverty) if _is_figure(econ_poverty) else 0.0))
    if row.get("beneficiaries_share") is not None:
        gain = [_dig(econ, ("intra_decile", "all", k)) for k in ("gain_more_5pct", "gain_less_5pct")]
        _require(all(_is_figure(g) for g in gain),
                 f"{label} economy intra_decile gain shares are not finite numbers")
        verified.append(_close("beneficiaries_share", row["beneficiaries_share"], sum(gain), SHARE_TOL))

    # 3. The sweep: the same reform on the same stack, one entry per year.
    if needs_sweep:
        sweep = json.loads(sweep_path.read_text(encoding="utf-8"))
        _measured_run(label, "sweep", sweep, row)
        if _claims_certification(row):
            sweep_cert = sweep.get("certification")
            sweep_cert = sweep_cert if isinstance(sweep_cert, dict) else {}
            _require(sweep_cert.get("certified") is True,
                     "row is certified but the ten-year sweep is not — "
                     f"{sweep_cert.get('warning') or 'sweep carries no certification'}")
            _drift("sweep certification", row.get("certification"), sweep_cert)
        years = sweep.get("years")
        _require(isinstance(years, list) and all(isinstance(y, dict) for y in years),
                 f"{label} sweep years are not a list of entries")
        numbers = [y.get("year") for y in years]
        _require(len(numbers) == 10
                 and all(isinstance(n, int) and not isinstance(n, bool) for n in numbers)
                 and numbers == list(range(numbers[0], numbers[0] + 10)),
                 f"{label} sweep years {numbers} are not ten consecutive years")
        _require(row.get("year") in numbers,
                 f"{label} row year {row.get('year')} is outside the sweep's {numbers[0]}-{numbers[-1]}")
        for entry in years:
            y = entry["year"]
            _require(set(entry) == {"year"} | set(SWEEP_YEAR_FIELDS),
                     f"{label} sweep {y} entry carries {sorted(entry)}, not the recorded fields")
            _require(all(_is_figure(entry[f]) for f in SWEEP_YEAR_FIELDS),
                     f"{label} sweep {y} carries a field that is not a finite number: "
                     f"{ {f: entry[f] for f in SWEEP_YEAR_FIELDS if not _is_figure(entry[f])} }")
            tax, benefit = entry["tax_revenue_impact"], entry["benefit_spending_impact"]
            _one_run(label, f"sweep {y} budgetary_impact", entry["budgetary_impact"],
                     "its tax_revenue_impact - benefit_spending_impact", tax - benefit)
        same_year = years[numbers.index(row["year"])]
        for field, path in SWEEP_YEAR_FIELDS.items():
            _one_run(label, f"sweep {row['year']} {field}", same_year[field],
                     f"economy {'.'.join(path)}", _dig(econ, path))
        total = sweep.get("ten_year_budgetary_impact")
        _require(_is_figure(total), f"{label} sweep total {total!r} is not a finite number")
        resum = sum(y["budgetary_impact"] for y in years)
        _require(abs(resum - total) <= _same_run_tol(total),
                 f"{label} sweep years re-sum to {resum}, not its total {total}")
        # 4b. The ten-year figure and its window label, as transcribed.
        if row.get("ten_year_budgetary_impact") is not None:
            verified.append(_close("ten_year_budgetary_impact", row["ten_year_budgetary_impact"],
                                   total, _money_tol(total)))
        if row.get("ten_year_window") is not None:
            _drift("ten_year_window", row.get("ten_year_window"), f"{numbers[0]}-{numbers[-1]}")
            verified.append("ten_year_window")
    return verified


def _verify_against_artifacts(slug: str, provision_index: int, rows: list[dict]) -> None:
    """Verify EVERY row. A row that claims certification must be grounded by its
    run's artifacts and match them; an ungrounded uncertified row may attach
    (its page withholds every figure) and is reported as unverified. Every row,
    grounded or not, must price the bill's own reform or be held for it."""
    for i, row in enumerate(rows):
        label = f"{slug}[{provision_index}] row {i}"
        _reform_is_the_bill(label, STATUTE.get((slug, provision_index)), row)
        ground = _grounding_for(slug, provision_index, row)
        if ground is None:
            if _claims_certification(row):
                raise SystemExit(f"REFUSED: {label} claims certified: true but no run artifacts "
                                 "ground it — add the run's economy, sweep and compute-row "
                                 "artifacts to GROUNDING")
            print(f"note: {label} has no run artifacts — unverified, and the page withholds "
                  "its figures", file=sys.stderr)
            continue
        verified = _verify_row(label, row, ground)
        print(f"{label} verified against run artifacts: {', '.join(verified) or 'provenance only'}")


def _reform_is_the_bill(label: str, statute: dict | None, row: dict) -> None:
    """Every row, certified or not, prices its provision's STATUTE reform or
    carries publication_hold "reform_mismatch": the hold is required exactly
    when the reform differs, so a proxy cannot attach unheld and a stale hold
    cannot outlive the run that fixed it."""
    hold = row.get("publication_hold")
    _require(hold is None or (isinstance(hold, str) and hold in PUBLICATION_HOLDS),
             f"{label} publication_hold {hold!r} is not one of {list(PUBLICATION_HOLDS)}")
    _require(statute is not None, f"{label}: no statutory reform is registered for its "
             "provision — add the reform its text encodes to STATUTE before attaching any row")
    encodes = _json_same(row.get("reform"), statute)
    if hold == "reform_mismatch":
        _require(not encodes, f"{label} is held for a reform mismatch, but its reform is the "
                 "bill's text — drop the hold")
    else:
        _require(encodes, f"{label} prices reform {_canonical_json(row.get('reform'))}, not the "
                 f"bill's {_canonical_json(statute)} — hold it with publication_hold: reform_mismatch")


def _row_shape(label: str, row: dict) -> None:
    """What every row must be before anything else is checked, grounded or not:
    finite numbers throughout (JSON has no NaN or infinity, and the page's
    loader fails on them), a JSON-boolean `certified`, a parameter reform, and
    provenance identifiers in the shapes the card renders."""
    _require(isinstance(row, dict), f"{label} is not a JSON object")
    bad = [p for p, v in _leaves(row) if isinstance(v, float) and not math.isfinite(v)]
    _require(not bad, f"{label} carries non-finite numbers at {bad}")
    cert = row.get("certification")
    _require(cert is None or (isinstance(cert, dict) and isinstance(cert.get("certified"), bool)),
             f"{label} certification must be null or carry a JSON-boolean certified, not "
             f"{(cert.get('certified') if isinstance(cert, dict) else cert)!r}")
    _require(_is_parameter_reform(row.get("reform")),
             f"{label} reform is not a parameter reform (parameter paths to date periods to a "
             "number or boolean)")
    for field in SHAPES:
        value = row.get(field)
        _require(value is None or _shape_ok(field, value),
                 f"{label} {field} {value!r} is not in the shape the page renders")


def _leaves(obj, path: str = ""):
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield from _leaves(value, f"{path}.{key}" if path else str(key))
    elif isinstance(obj, list):
        for i, value in enumerate(obj):
            yield from _leaves(value, f"{path}[{i}]")
    else:
        yield path, obj


def _canonical(value):
    """One JSON spelling per value under _json_same's equality: an integral
    float is written as the integer it equals (0.0 and 0 are one JSON number);
    a boolean stays a boolean; keys sort."""
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {k: _canonical(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_canonical(v) for v in value]
    return value


def _canonical_json(value) -> str:
    return json.dumps(_canonical(value), sort_keys=True, ensure_ascii=False)


def _row_key(row: dict) -> tuple:
    """A row's identity for grounding lookup and in-place replacement, under the
    same equality as _json_same (r5 review GG4: 0.0 and 0 matched there but not
    here, so a reattach kept an old publishable row beside the new one)."""
    return tuple(_canonical_json(row.get(k)) for k in ("model", "reform", "year", "dataset"))


def _check_certification_claims(rows: list[dict]) -> None:
    for row in rows:
        cert = row.get("certification")
        if isinstance(cert, dict) and cert.get("certified") is True and not _certification_consistent(row):
            raise SystemExit("REFUSED: row claims certified: true but its certification does not "
                             f"match its provenance: {json.dumps(cert, sort_keys=True)}")
        if row.get("publication_hold") is not None:
            print(f"note: attaching a row on publication hold ({row.get('publication_hold')!r}) — "
                  "the page withholds its figures (POLICYENGINE.md §0.2)", file=sys.stderr)
        elif not publishable_compute_row(row):
            print("note: attaching an UNCERTIFIED row — the page withholds its figures "
                  "(POLICYENGINE.md §0.2)", file=sys.stderr)


def attach(slug: str, provision_index: int, rows: list[dict]) -> Path:
    """Replace the provision's rows that share a submitted row's identity, then
    verify the whole list as it will be written, retained rows included, and
    write only what serializes as strict JSON."""
    for i, row in enumerate(rows):
        _row_shape(f"{slug}[{provision_index}] submitted row {i}", row)
    path = BILLS_DIR / f"{slug}.json"
    artifact = json.loads(path.read_text(encoding="utf-8"), parse_constant=_refuse_constant)
    provisions = artifact["provisions"]
    if provision_index >= len(provisions):
        raise SystemExit(f"{slug}: provision {provision_index} out of range ({len(provisions)})")
    existing = provisions[provision_index].get("compute") or []
    keep = [r for r in existing if _row_key(r) not in {_row_key(n) for n in rows}]
    merged = keep + rows
    for i, row in enumerate(merged):
        _row_shape(f"{slug}[{provision_index}] row {i}", row)
    _check_certification_claims(merged)
    _verify_against_artifacts(slug, provision_index, merged)
    provisions[provision_index]["compute"] = merged
    try:
        text = json.dumps(artifact, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    except ValueError as e:  # a non-finite number elsewhere in the bill (1e309 parses as inf)
        raise SystemExit(f"REFUSED: {slug}.json would not serialize as strict JSON ({e}); "
                         "nothing written") from None
    with path.open("w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    return path


def _refuse_constant(name: str):
    raise SystemExit(f"REFUSED: {name} is not JSON")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Attach audited compute rows to bill.json")
    ap.add_argument("slug")
    ap.add_argument("--provision", type=int, default=0)
    ap.add_argument("--row", help="path to a JSON file holding one compute row (or a list)")
    args = ap.parse_args(argv)

    if args.row:
        loaded = json.loads(Path(args.row).read_text(encoding="utf-8"), parse_constant=_refuse_constant)
        rows = loaded if isinstance(loaded, list) else [loaded]
    else:
        rows = ROWS.get((args.slug, args.provision))
        if not rows:
            print(f"no registered rows for ({args.slug}, {args.provision}); pass --row", file=sys.stderr)
            return 1
    path = attach(args.slug, args.provision, rows)
    print(f"attached {len(rows)} compute row(s) -> {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
