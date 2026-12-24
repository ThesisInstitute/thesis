"""The registrable BLS Public Data API specs and their docket entries.

Fixture bytes are official keyless API responses captured 2026-09-20 and, for
the six Table A-19 rows, 2026-09-25 and 2026-09-26 (see
``tests/fixtures/bls_api/README.md``). They prove the parser, the transforms
and the binding; they are never resolution evidence.

Twelve specs are registrable, and all twelve have docket templates. Three of
them (``FOLDED_BY_D353`` below) waited until Chronicle folded their duplicate
lineages (Max's ruling d353; PolicyEngine/chronicle#344).
"""

from __future__ import annotations

import copy
import datetime as dt
import errno
import glob
import gzip
import hashlib
import itertools
import json
import os
import pathlib
import shutil
import sys
import tempfile
from decimal import Decimal
from typing import Any
from unittest import mock

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import register_targets  # noqa: E402
import resolve_pending  # noqa: E402
import roll_docket  # noqa: E402
from verify_custody import CustodyError, verify_run  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "bls_api"

# series -> (fixture file, sha256 of the captured bytes, the latest month in
# the capture, the value BLS's own release printed for that month first).
CAPTURES = {
    "bls.cps.unemployment_rate": (
        "LNS14000000-2026-2026.json",
        "8a990a8d0a5d513c13e5423ad8aeed8aba6446b551625d53fe2328f9cb7110d3",
        "2026-08",
        4.1,
    ),
    "bls.cpi.u.headline_mom": (
        "CUSR0000SA0-2025-2026.json",
        "18afe3d6ac49e1db380d18fb657c0e0479ab03a8ce47b5ecfe982ed079aa3d5a",
        "2026-08",
        0.4,
    ),
    "bls.cpi.u.core_mom": (
        "CUSR0000SA0L1E-2026-2026.json",
        "1aa489932a6895a1f0309744717a4b434350db3ffe7a2ddc9d8e94f6ce66cb1d",
        "2026-08",
        0.3,
    ),
    "bls.jolts.job_openings": (
        "JTS000000000000000JOL-2026-2026.json",
        "5dea3ebccdaa2bafd965272a8843d04035df48ee69bafcab817a797e00a0e0b0",
        "2026-07",
        7.271,
    ),
    "bls.jolts.quits_rate": (
        "JTS000000000000000QUR-2026-2026.json",
        "4aea5ae03362fe9f36160ac62574f1eccfbcdea65f777c9949f8157a022cdf71",
        "2026-07",
        1.9,
    ),
    "bls.ces.nonfarm_payrolls.change": (
        "CES0000000001-2026-2026.json",
        "d0c8d0236ccc51b4bcc7e0dbb3dba73cb6fd834446d722301b43a399cbe0afd3",
        "2026-08",
        162.0,
    ),
    # Table A-19 rows: the August figure the 2026-09-04 release printed, in
    # thousands, divided by 1,000 (tests/fixtures/a19).
    "bls.cps.employed_people_by_occupation.business_financial_operations": (
        "LNU02032454-2026-2026.json",
        "8736f84807450744285a9c75f6f3ec7ce9af0c2972c90a2a176d1ba098c7cd10",
        "2026-08",
        10.167,
    ),
    "bls.cps.employed_people_by_occupation.computer_mathematical": (
        "LNU02032455-2026-2026.json",
        "af021869dffc4f654216e7d7c20dbcbdcedf937c21a62a31530a7042f2af86fc",
        "2026-08",
        7.010,
    ),
    "bls.cps.employed_people_by_occupation.healthcare_support": (
        "LNU02032463-2026-2026.json",
        "0fae2a5e4b15112f7201bbfbdd15aa25944fc64d69b9e8d1b0bc7f67ca7dc410",
        "2026-08",
        5.709,
    ),
    "bls.cps.employed_people_by_occupation.office_administrative_support": (
        "LNU02032207-2026-2026.json",
        "8ef8b905b38944647eec5ce458982f011a5d7111c09ef0be377af7cea3cd69c5",
        "2026-08",
        16.154,
    ),
    "bls.cps.employed_people_by_occupation.production": (
        "LNU02032213-2026-2026.json",
        "5df0aacd93bc56747c8d54638a6a294116c768a0ac0e2476ac527d6afddaaf86",
        "2026-08",
        7.716,
    ),
    "bls.cps.employed_people_by_occupation.transportation_material_moving": (
        "LNU02032214-2026-2026.json",
        "1ddb775262040e244afdb4ff13cd6549deac7482b0eecfd411f25eb48f6c3241",
        "2026-08",
        12.011,
    ),
}
REGISTRABLE = sorted(CAPTURES)
# Chronicle held two observed lineages for each of these concepts: the
# hand-recorded May 2026 print with a bespoke entity and every resolver print
# with economy/aggregate. Chronicle folded them into the economy/aggregate
# lineage (Max's ruling d353, PolicyEngine/chronicle#344), the docket pins
# moved there, and the series took their templates
# (docs/anchor-verifications.md).
FOLDED_BY_D353 = (
    "bls.cps.unemployment_rate",
    "bls.cpi.u.headline_mom",
    "bls.cpi.u.core_mom",
)
DOCKETED = REGISTRABLE


def _rows(series: str) -> dict[str, dict]:
    name, digest, _, _ = CAPTURES[series]
    raw = (FIXTURES / name).read_bytes()
    assert hashlib.sha256(raw).hexdigest() == digest
    spec = resolve_pending.BLS_API_ADAPTERS[series]
    rows = resolve_pending.bls_rows_from_payload(raw, spec["series_id"])
    assert rows
    return rows


def _gate(series: str) -> str:
    return resolve_pending.BLS_API_ADAPTERS[series].get(
        "first_print_gate", "latest_preliminary"
    )


def test_the_registrable_set_is_exactly_the_specs_with_a_binding() -> None:
    declared = sorted(
        stem
        for stem, spec in resolve_pending.BLS_API_ADAPTERS.items()
        if resolve_pending.bls_api_binding_template(spec) is not None
    )
    assert declared == REGISTRABLE


@pytest.mark.parametrize("series", REGISTRABLE)
def test_anchors_reproduce_exactly_from_captured_official_bytes(series: str) -> None:
    spec = resolve_pending.BLS_API_ADAPTERS[series]
    rows = _rows(series)
    assert len(spec["anchors"]) >= resolve_pending.BLS_API_MIN_ANCHORS
    assert spec["anchor_unit"] == "emitted"
    for period, expected in spec["anchors"].items():
        # Zero tolerance at admission: the runtime tolerance exists only for
        # BLS's later annual revisions.
        assert resolve_pending.bls_transformed_value(rows, spec, period) == (
            expected,
            None,
        )
    assert resolve_pending.bls_spec_anchor_mismatches(rows, spec) == []


@pytest.mark.parametrize("series", REGISTRABLE)
def test_latest_month_resolves_to_the_published_first_print(series: str) -> None:
    spec = resolve_pending.BLS_API_ADAPTERS[series]
    rows = _rows(series)
    _, _, latest, published = CAPTURES[series]
    assert max(rows) == latest
    gated, refusal = resolve_pending.bls_first_print(rows, latest, _gate(series))
    assert refusal is None and gated is not None
    assert resolve_pending.bls_transformed_value(rows, spec, latest) == (
        published,
        None,
    )


@pytest.mark.parametrize("series", REGISTRABLE)
def test_a_month_that_is_no_longer_latest_is_refused(series: str) -> None:
    rows = _rows(series)
    revised = sorted(rows)[-2]
    value, refusal = resolve_pending.bls_first_print(rows, revised, _gate(series))
    assert value is None
    assert "first-print window was missed" in (refusal or "")


def test_the_api_no_longer_serves_a_revised_first_print() -> None:
    # BLS printed June 2026 openings as 7,359 (release of 2026-08-04) and July
    # 2026 payrolls as -23 (2026-08-07). One release later the API serves the
    # revisions, which is why no anchor is a first print.
    openings = resolve_pending.BLS_API_ADAPTERS["bls.jolts.job_openings"]
    assert resolve_pending.bls_transformed_value(
        _rows("bls.jolts.job_openings"), openings, "2026-06"
    ) == (7.182, None)
    payrolls = resolve_pending.BLS_API_ADAPTERS["bls.ces.nonfarm_payrolls.change"]
    assert resolve_pending.bls_transformed_value(
        _rows("bls.ces.nonfarm_payrolls.change"), payrolls, "2026-07"
    ) == (21.0, None)


def test_preliminary_gate_needs_the_footnote_and_cps_cpi_rows_have_none() -> None:
    for series in ("bls.cps.unemployment_rate", "bls.cpi.u.headline_mom"):
        rows = _rows(series)
        assert not any(state["preliminary"] for state in rows.values())
        assert _gate(series) == "latest_month"
        _, refusal = resolve_pending.bls_first_print(
            rows, max(rows), "latest_preliminary"
        )
        assert refusal is not None
    payroll_rows = _rows("bls.ces.nonfarm_payrolls.change")
    # CES flags its latest TWO months; only the latest passes the gate.
    assert [p for p, s in sorted(payroll_rows.items()) if s["preliminary"]] == [
        "2026-07",
        "2026-08",
    ]


def test_a_change_across_an_unpublished_month_is_refused() -> None:
    spec = resolve_pending.BLS_API_ADAPTERS["bls.cpi.u.headline_mom"]
    rows = _rows("bls.cpi.u.headline_mom")
    # Official bytes: BLS published no October 2025 CPI (value "-").
    assert "2025-10" not in rows and "2025-09" in rows and "2025-11" in rows
    value, refusal = resolve_pending.bls_transformed_value(rows, spec, "2025-11")
    assert value is None
    assert "2025-10 has no served value" in (refusal or "")
    # An absent TARGET month defers instead.
    assert resolve_pending.bls_transformed_value(rows, spec, "2026-09") == (
        None,
        None,
    )


def test_a_rounded_negative_zero_is_emitted_as_zero() -> None:
    spec = resolve_pending.BLS_API_ADAPTERS["bls.cpi.u.core_mom"]
    value, _ = resolve_pending.bls_transformed_value(
        _rows("bls.cpi.u.core_mom"), spec, "2026-06"
    )
    # 336.065 / 336.121 rounds to -0.0; BLS printed "unchanged".
    assert value == 0.0 and json.dumps(value) == "0.0"


def test_emitted_anchor_check_catches_a_wrong_scale_and_a_missing_month() -> None:
    spec = resolve_pending.BLS_API_ADAPTERS["bls.jolts.job_openings"]
    rows = _rows("bls.jolts.job_openings")
    unscaled = {**spec, "scale": 1}
    assert len(resolve_pending.bls_spec_anchor_mismatches(rows, unscaled)) == 3
    without_may = {p: s for p, s in rows.items() if p != "2026-05"}
    problems = resolve_pending.bls_spec_anchor_mismatches(without_may, spec)
    assert problems == ["2026-05=missing (not served; verified 7.537)"]


def test_legacy_specs_keep_the_served_level_anchor_check() -> None:
    spec = resolve_pending.BLS_API_ADAPTERS["bls.laus.colorado.labor_force"]
    assert "anchor_unit" not in spec
    rows = {
        p: {"value": v, "latest": False, "preliminary": False}
        for p, v in spec["anchors"].items()
    }
    assert resolve_pending.bls_spec_anchor_mismatches(rows, spec) == []
    # And the transform still scales persons to one-decimal thousands.
    assert resolve_pending.bls_transformed_value(rows, spec, "2026-06") == (
        3193.3,
        None,
    )


# --- registration ---------------------------------------------------------


def _target(
    series: str, *, period: str = "2030-01", release: str = "2030-02-08"
) -> dict:
    spec = resolve_pending.BLS_API_ADAPTERS[series]
    return {
        "series": series,
        "period": period,
        "catalogSlug": f"{roll_docket.slugify_series(series)}-{period}",
        "targetUnit": spec["unit"],
        "valueScale": spec.get("scale", 1),
        "sourceBinding": resolve_pending.bls_api_binding_template(spec),
        "expectedReleaseDate": release,
        "releaseCalendarUrl": "https://www.bls.gov/schedule/news_release/empsit.htm",
        "previousTarget": {
            "period": "2029-12",
            # The payroll series' real previous targets carry this alias.
            "dataPointId": (
                "bls.ces.total_nonfarm.payroll_employment.change.sa.2029-12.first_print"
            ),
            "country": "US",
            "unit": spec["unit"],
            "resolutionDate": "2030-01-10",
            "resolutionSource": "Employment Situation",
            "resolutionSourceUrl": "https://www.bls.gov/news.release/empsit.nr0.htm",
            "sourceContext": ["https://fred.stlouisfed.org/series/PAYEMS"],
        },
    }


def _contract(series: str) -> dict:
    return register_targets.build_contract(_target(series), dt.date(2030, 1, 2))


def _refusal(contract: dict) -> str | None:
    return resolve_pending.execution_plan_refusal(
        {"contract": contract, "targetContentHash": None}
    )


@pytest.mark.parametrize("series", REGISTRABLE)
def test_registrar_builds_the_contract_the_executor_admits(series: str) -> None:
    contract = _contract(series)
    binding = contract["sourceBinding"]
    # Canonical id, not an edit of the previous target's alias.
    assert contract["dataPointId"] == f"{series}.2030_01.first_print"
    # The previous forecast's research hosts do not widen custody.
    assert binding["allowedHosts"] == ["api.bls.gov"]
    assert binding["expectedReleaseWindow"] == {
        "start": "2030-02-08",
        "end": "2030-02-08",
    }
    spec = resolve_pending.BLS_API_ADAPTERS[series]
    assert resolve_pending.bls_api_binding_matches_spec(binding, spec)
    assert _refusal(contract) is None
    assert _refusal(json.loads(json.dumps(contract))) is None


def test_the_appended_fact_would_bind_to_the_registered_contract() -> None:
    series = "bls.ces.nonfarm_payrolls.change"
    contract = _contract(series)
    spec = resolve_pending.BLS_API_ADAPTERS[series]
    url = resolve_pending.BLS_API_URL.format(
        series=spec["series_id"], start=2026, end=2030
    )
    row = resolve_pending.generic_fact(
        contract["dataPointId"],
        spec,
        "month",
        "2030-01",
        162.0,
        dt.date(2030, 2, 8),
        url,
        "timeseries/data (BLS Public Data API v2)",
    )
    # A one-month change consumes two served rows.
    assert row["source_row_keys"] == ["2030-01", "2029-12"]
    projection = resolve_pending.source_binding_projection(
        {"contract": contract}, row, b"{}"
    )
    assert projection["series"] == series
    assert projection["transform"] == {
        "operation": "difference_previous_period",
        "factor": 1,
    }


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (
            lambda c: c["sourceBinding"]["transform"].update(round=2),
            "not the reviewed BLS API template",
        ),
        (
            lambda c: c["sourceBinding"].update(
                allowedHosts=["api.bls.gov", "www.bls.gov"]
            ),
            "not the reviewed BLS API template",
        ),
        (
            lambda c: c["sourceBinding"].update(sourceSeriesId="CUUR0000SA0"),
            "not the reviewed BLS API template",
        ),
        (
            lambda c: c["sourceBinding"]["expectedReleaseWindow"].update(
                end="2030-02-16"
            ),
            "is not a one-day window",
        ),
        (lambda c: c.update(unit="percent"), "the bls_api executor emits"),
        (
            # Both families claim this stem and the registered adapter decides,
            # so an ALFRED-bound contract is judged by the ALFRED predicate.
            lambda c: c["sourceBinding"].update(adapter="alfred-fred"),
            "is not the ALFRED series 'CPIAUCSL'",
        ),
        (lambda c: c["sourceBinding"].update(adapter="generic-url"), "generic-url"),
    ],
)
def test_contract_drift_is_refused(mutate, expected: str) -> None:
    contract = _contract("bls.cpi.u.headline_mom")
    mutate(contract)
    assert expected in (_refusal(contract) or "")


def test_a_stem_only_this_family_claims_refuses_another_adapter() -> None:
    contract = _contract("bls.jolts.quits_rate")
    contract["sourceBinding"]["adapter"] = "alfred-fred"
    assert "is not one the bls_api family resolves" in (_refusal(contract) or "")


def test_a_legacy_stem_cannot_register_under_the_bls_api_adapter() -> None:
    contract = _contract("bls.jolts.quits_rate")
    stem = "bls.ces.home_health_care_services.employment"
    contract.update(
        series=stem, dataPointId=f"{stem}.2030_01.first_print", unit="thousands"
    )
    assert "no reviewed registrable binding" in (_refusal(contract) or "")


def test_too_few_anchors_refuse_admission(monkeypatch: pytest.MonkeyPatch) -> None:
    series = "bls.jolts.quits_rate"
    spec = copy.deepcopy(resolve_pending.BLS_API_ADAPTERS[series])
    spec["anchors"] = {"2026-04": 1.9, "2026-05": 2.0}
    monkeypatch.setitem(resolve_pending.BLS_API_ADAPTERS, series, spec)
    assert "fewer than three verified anchors" in (_refusal(_contract(series)) or "")


def test_binding_without_hosts_is_not_the_reviewed_template() -> None:
    # source_binding_projection checks the appended fact's host only when the
    # registration lists hosts, so the run-time predicate must require them.
    series = "bls.jolts.quits_rate"
    spec = resolve_pending.BLS_API_ADAPTERS[series]
    binding = _contract(series)["sourceBinding"]
    assert resolve_pending.bls_api_binding_matches_spec(binding, spec)
    hostless = {k: v for k, v in binding.items() if k != "allowedHosts"}
    assert not resolve_pending.bls_api_binding_matches_spec(hostless, spec)
    assert not resolve_pending.bls_api_binding_matches_spec(
        {**binding, "allowedHosts": []}, spec
    )


def test_gate_refuses_a_bounded_basis_the_executor_could_not_run() -> None:
    # main() refuses a resolve-by-bound target once its registered window
    # closes, and this family's window is one day. JOLTS publishes after the
    # daily run, so such a contract could never resolve.
    target = _target("bls.jolts.quits_rate")
    target.update(
        resolutionDateBasis="resolve-by-bound",
        resolutionDate="2030-02-08",
        expectedReleaseWindow={"start": "2030-02-08", "end": "2030-02-08"},
    )
    bounded = register_targets.build_contract(target, dt.date(2030, 1, 2))
    assert bounded["resolutionDateBasis"] == "resolve-by-bound"
    assert "resolves only the 'release-calendar' basis" in (_refusal(bounded) or "")
    # An explicit default basis is the same contract semantics and is admitted.
    explicit = _contract("bls.jolts.quits_rate")
    explicit["resolutionDateBasis"] = "release-calendar"
    assert _refusal(explicit) is None


def test_gate_refuses_an_id_that_routes_to_another_month() -> None:
    contract = _contract("bls.jolts.quits_rate")
    contract["period"] = "2030-02"
    assert "routes to 2030-01 but the contract's period is '2030-02'" in (
        _refusal(contract) or ""
    )


def test_bls_api_is_calendar_gated_in_both_modules() -> None:
    # Dropping either membership silently stops requiring an official date.
    adapter = resolve_pending.BLS_API_BINDING_ADAPTER
    assert adapter in register_targets.CALENDAR_GATED_SOURCE_ADAPTERS
    assert adapter in roll_docket.OFFICIAL_CALENDAR_ADAPTERS
    assert adapter in roll_docket.CALENDAR_GATED_SOURCE_ADAPTERS
    assert adapter in register_targets.CUSTODY_PINNED_HOST_ADAPTERS
    assert adapter in register_targets.CANONICAL_ID_SOURCE_ADAPTERS
    with pytest.raises(register_targets.RegistrationError, match="releaseCalendarUrl"):
        target = _target("bls.jolts.quits_rate")
        del target["releaseCalendarUrl"]
        register_targets.build_contract(target, dt.date(2030, 1, 2))


def test_an_exact_half_rounds_by_one_rule_not_by_float_noise() -> None:
    spec = resolve_pending.BLS_API_ADAPTERS["bls.cpi.u.headline_mom"]

    def pct(prior: float, current: float) -> float | None:
        rows = {
            "2030-01": {"value": prior, "latest": False, "preliminary": False},
            "2030-02": {"value": current, "latest": True, "preliminary": False},
        }
        return resolve_pending.bls_transformed_value(rows, spec, "2030-02")[0]

    # Exactly +0.25 and +0.75: binary float ``round`` gave 0.2 and 0.8.
    assert pct(320.000, 320.800) == 0.3
    assert pct(320.000, 322.400) == 0.8
    assert pct(320.000, 319.200) == -0.3
    # Not ties: unchanged by the rule.
    assert pct(332.813, 334.131) == 0.4


def test_the_unemployment_note_does_not_claim_cps_is_never_revised() -> None:
    note = resolve_pending.BLS_API_ADAPTERS["bls.cps.unemployment_rate"][
        "evidence_notes"
    ]
    assert "January 2026" in note and "population-control" in note
    # The committed capture carries BLS's own footnote saying so.
    raw = json.loads((FIXTURES / CAPTURES["bls.cps.unemployment_rate"][0]).read_text())
    january = next(
        row
        for row in raw["Results"]["series"][0]["data"]
        if row["year"] == "2026" and row["period"] == "M01"
    )
    assert "revised to incorporate updated population controls" in json.dumps(january)


# --- the resolver's own loop ---------------------------------------------------


def _served_through(
    raw: bytes, end_year: int, extra_rows: tuple[tuple[str, str, bool], ...]
) -> bytes:
    """What BLS would serve for a request that ends at ``end_year``.

    ``extra_rows`` are ``(period, value, marked latest)`` months published
    after the capture. They take over its "latest" marker, and every row past
    ``end_year`` is dropped. A capture that needs neither keeps its own bytes.
    """
    payload = json.loads(raw)
    (served,) = payload["Results"]["series"]
    captured = served["data"]
    data = captured
    if extra_rows:
        data = [
            {
                "year": period[:4],
                "period": f"M{period[5:]}",
                **({"latest": "true"} if latest else {}),
                "value": value,
                "footnotes": [{}],
            }
            for period, value, latest in sorted(extra_rows, reverse=True)
        ] + [{k: v for k, v in row.items() if k != "latest"} for row in captured]
    data = [row for row in data if int(row["year"]) <= end_year]
    if data == captured:
        return raw
    served["data"] = data
    return json.dumps(payload).encode()


def _run_main(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    series: str,
    period: str,
    release: str,
    now: str,
    forecast_resolution_date: str | None = None,
    registered: bool = True,
    fetch_allowed: bool = True,
    ledger: str = "",
    dry_run: bool = True,
    exit_code: int = 0,
    extra_rows: tuple[tuple[str, str, bool], ...] = (),
    end_years: list[int] | None = None,
) -> tuple[str, str]:
    """Drive ``main()`` over one pending reference; returns (ref, stdout).

    The fetch serves the capture plus ``extra_rows``, cut at the end year the
    resolver asks for. Each end year asked for is appended to ``end_years``.
    """
    spec = resolve_pending.BLS_API_ADAPTERS[series]
    contract = register_targets.build_contract(
        _target(series, period=period, release=release), dt.date(2026, 1, 2)
    )
    ref = contract["dataPointId"]
    registrations = (
        {ref: {"targetContentHash": "a" * 64, "contract": contract}}
        if registered
        else {}
    )
    captured = (FIXTURES / CAPTURES[series][0]).read_bytes()

    def fetch(series_id: str, start: int, end: int):
        if not fetch_allowed:
            raise AssertionError("a keyless BLS request was spent on a refused ref")
        if end_years is not None:
            end_years.append(end)
        raw = _served_through(captured, end, extra_rows)
        rows = resolve_pending.bls_rows_from_payload(raw, spec["series_id"])
        url = resolve_pending.BLS_API_URL.format(series=series_id, start=start, end=end)
        return rows, raw, url, now

    resolution_date = forecast_resolution_date or release
    forecast = {"resolutionDate": resolution_date, "unit": spec["unit"]}
    monkeypatch.setattr(
        resolve_pending,
        "load_thesis_log",
        lambda _url: {"entries": [], "resolutionLinks": []},
    )
    monkeypatch.setattr(resolve_pending, "pending_claims_refs", lambda _log: [])
    monkeypatch.setattr(
        resolve_pending,
        "pending_adapter_refs",
        lambda _log: [
            (ref, "bls_api", spec, "month", period, resolution_date, forecast)
        ],
    )
    monkeypatch.setattr(
        resolve_pending, "ledger_state", lambda *_args: (ledger, "blob", "b" * 40)
    )
    monkeypatch.setattr(
        resolve_pending, "registration_contracts", lambda: registrations
    )
    monkeypatch.setattr(resolve_pending, "utc_now", lambda: now)
    # main() skips a release later than the run's day, so that day is `now`'s
    # too: a test's result must not depend on the date the suite runs on.
    today = dt.date.fromisoformat(now[:10])
    monkeypatch.setattr(resolve_pending, "local_today", lambda: today)
    monkeypatch.setattr(resolve_pending, "bls_series_rows", fetch)
    argv = ["resolve_pending.py", *(["--dry-run"] if dry_run else [])]
    monkeypatch.setattr(sys, "argv", argv)
    assert resolve_pending.main() == exit_code
    return ref, capsys.readouterr().out


def test_resolver_captures_a_registered_first_print(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # July 2026 is the latest, still-preliminary month in the capture; BLS
    # released it on 2026-09-01 at 10:00 ET, after the 13:40 UTC run, so the
    # first capture is the next day's.
    ref, out = _run_main(
        monkeypatch,
        capsys,
        series="bls.jolts.quits_rate",
        period="2026-07",
        release="2026-09-01",
        now="2026-09-02T13:40:00Z",
    )
    assert f"resolve {ref} -> 1.9 percent" in out
    assert "dry-run: would append 1 row(s)" in out


def test_resolver_never_fetches_for_a_registrable_ref_with_no_registration(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Only this family claims the stem, so before it became registrable such a
    # reference reached no family at all. It must not now resolve contract-free.
    ref, out = _run_main(
        monkeypatch,
        capsys,
        series="bls.jolts.quits_rate",
        period="2026-07",
        release="2026-09-01",
        now="2026-09-02T13:40:00Z",
        registered=False,
        fetch_allowed=False,
    )
    assert "BINDING/ADAPTER MISMATCH (refusing, no registered bls-api binding" in out
    assert ref in out and "nothing new to record" in out


def test_a_december_print_is_refused_once_january_is_published(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # BLS's marker is wrong here: it still calls December the latest month.
    # Only the January row shows that December's first-print window has closed,
    # so the request has to reach into the next year to see it.
    ref, out = _run_main(
        monkeypatch,
        capsys,
        series="bls.cps.unemployment_rate",
        period="2026-12",
        release="2027-01-08",
        now="2027-02-06T13:40:00Z",
        extra_rows=(("2026-12", "4.0", True), ("2027-01", "4.2", False)),
    )
    assert f"FIRST-PRINT WINDOW MISSED (refusing): {ref}" in out
    assert "nothing new to record" in out


def test_a_december_print_resolves_while_it_is_the_last_month(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    end_years: list[int] = []
    ref, out = _run_main(
        monkeypatch,
        capsys,
        series="bls.cps.unemployment_rate",
        period="2026-12",
        release="2027-01-08",
        now="2027-01-09T13:40:00Z",
        extra_rows=(("2026-12", "4.0", True),),
        end_years=end_years,
    )
    assert f"resolve {ref} -> 4.0 percent" in out
    assert end_years == [2027]


def test_a_november_print_asks_for_its_own_year_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    end_years: list[int] = []
    ref, out = _run_main(
        monkeypatch,
        capsys,
        series="bls.cps.unemployment_rate",
        period="2026-11",
        release="2026-12-04",
        now="2026-12-05T13:40:00Z",
        extra_rows=(("2026-11", "4.0", True),),
        end_years=end_years,
    )
    assert f"resolve {ref} -> 4.0 percent" in out
    assert end_years == [2026]


@pytest.mark.parametrize("series", sorted(resolve_pending.BLS_API_ADAPTERS))
def test_every_bls_request_reaches_the_month_after_its_target(series: str) -> None:
    spec = resolve_pending.BLS_API_ADAPTERS[series]
    if spec["period_type"] == "year":
        # The annual spec already asks for one year more, and only one.
        assert resolve_pending.bls_fetch_end_year(spec, "2026") == 2027
        return
    assert [
        resolve_pending.bls_fetch_end_year(spec, f"2026-{month:02d}")
        for month in range(1, 13)
    ] == [2026] * 11 + [2027]


# --- routing ----------------------------------------------------------------


def _route(ref: str, registration: dict | None) -> list[str]:
    log = {
        "entries": [
            {
                "kind": "prediction_recorded",
                "forecastSlug": "slug",
                "resolutionDate": "2030-02-08",
                "unit": "percent",
            }
        ],
        "resolutionLinks": [
            {"status": "pending", "targetFactRef": ref, "forecastSlug": "slug"}
        ],
    }
    registrations = {} if registration is None else {ref: registration}
    return [
        route[1]
        for route in resolve_pending.pending_adapter_refs(
            log, registrations=registrations
        )
    ]


def test_a_stem_both_families_claim_routes_by_the_registered_adapter() -> None:
    series = "bls.cps.unemployment_rate"
    assert series in resolve_pending.ALFRED_ADAPTERS
    contract = _contract(series)
    ref = contract["dataPointId"]
    assert _route(ref, {"contract": contract}) == ["bls_api"]
    # An existing generic-url registration and a cell that predates bindings
    # keep the ALFRED route they had before this family became registrable.
    generic = copy.deepcopy(contract)
    generic["sourceBinding"]["adapter"] = "generic-url"
    assert _route(ref, {"contract": generic}) == ["alfred"]
    assert _route(ref, None) == ["alfred"]


def test_a_stem_only_this_family_claims_routes_here() -> None:
    series = "bls.jolts.quits_rate"
    assert series not in resolve_pending.ALFRED_ADAPTERS
    assert _route(f"{series}.2030_01.first_print", None) == ["bls_api"]


# --- docket -----------------------------------------------------------------


def _bls_api_docket_entries() -> list[dict]:
    registry = json.loads((ROOT / "scripts" / "docket_series.json").read_text())
    return [
        entry
        for entry in registry["series"]
        if (entry.get("extras") or {}).get("sourceBinding", {}).get("adapter")
        == resolve_pending.BLS_API_BINDING_ADAPTER
    ]


def test_docket_templates_are_the_executor_templates() -> None:
    entries = _bls_api_docket_entries()
    assert sorted(entry["series"] for entry in entries) == DOCKETED
    for entry in entries:
        spec = resolve_pending.BLS_API_ADAPTERS[entry["series"]]
        extras = entry["extras"]
        assert extras["sourceBinding"] == resolve_pending.bls_api_binding_template(spec)
        assert extras["targetUnit"] == spec["unit"]
        assert extras.get("valueScale", 1) == spec.get("scale", 1)
        assert entry["releaseCalendarUrl"].startswith(
            "https://www.bls.gov/schedule/news_release/"
        )


def test_bls_api_facts_join_the_lineage_the_docket_pins() -> None:
    # The fold is what makes these templates sound: Chronicle now holds one
    # observed lineage per concept, a fact the bls_api executor writes lands in
    # it, and the docket pins it. If a spec ever sets another entity, or the
    # catalog splits again, this fails before a fact lands in an unpinned
    # lineage.
    registry = json.loads((ROOT / "scripts" / "docket_series.json").read_text())
    entries = {entry["series"]: entry for entry in registry["series"]}
    waived = json.loads((ROOT / "waivers.json").read_text())["waivers"][
        "templateless_docket_series"
    ]["members"]
    catalog = json.loads(
        (ROOT / "tests" / "fixtures" / "ledger_series_catalog.json").read_text()
    )["series"]
    for series in FOLDED_BY_D353:
        spec = resolve_pending.BLS_API_ADAPTERS[series]
        entry = entries[series]
        assert entry["extras"]["sourceBinding"] == (
            resolve_pending.bls_api_binding_template(spec)
        )
        assert series not in waived
        lineages = [
            row
            for row in catalog
            if row.get("concept") == series and row.get("status") != "docket-only"
        ]
        assert len(lineages) == 1, series
        (lineage,) = lineages
        assert entry["ledger"]["uuid"] == lineage["uuid"], series
        url = resolve_pending.BLS_API_URL.format(
            series=spec["series_id"], start=2029, end=2030
        )
        fact = resolve_pending.generic_fact(
            f"{series}.2030_01.first_print",
            spec,
            "month",
            "2030-01",
            0.1,
            dt.date(2030, 2, 8),
            url,
            "timeseries/data (BLS Public Data API v2)",
        )
        assert fact["entity"] == lineage["entity"], series
        assert {
            key: fact["geography"].get(key) for key in ("level", "id", "vintage")
        } == {
            key: lineage["geography"].get(key) for key in ("level", "id", "vintage")
        }, series


def test_docket_templates_pass_the_prospector_binding_schema() -> None:
    # A later proposal for the series carries this binding as its
    # previousTarget.sourceBinding, and the prospector accepts only its own
    # adapter list and an exact {operation, factor} transform.
    import prospect_targets

    for entry in _bls_api_docket_entries():
        binding = entry["extras"]["sourceBinding"]
        assert prospect_targets._source_binding_errors(binding) == []


def test_docket_calendar_never_covers_a_period_another_adapter_registered() -> None:
    # The immutable generic-url registrations for these series stay as they
    # are. The roller skips a calendar-gated period without a committed date,
    # so leaving those periods out means this adapter cannot mint a second
    # target for one of them.
    #
    # A period the roller has registered FROM this calendar is not such a
    # period: it is the adapter's own target, and the calendar keeps naming
    # it. The roll of 2026-10-02 registered October 2026 for payroll change,
    # job openings and the quits rate that way. What must hold for those is
    # that the period has one target, not two.
    elsewhere: dict[str, set[str]] = {}
    own: dict[tuple[str, str], set[str]] = {}
    for path in glob.glob(str(ROOT / "records" / "targets" / "*.json")):
        for contract in json.loads(pathlib.Path(path).read_text()).get("targets", []):
            series, period = contract["series"], contract["period"]
            adapter = contract["sourceBinding"]["adapter"]
            if adapter == resolve_pending.BLS_API_BINDING_ADAPTER:
                own.setdefault((series, period), set()).add(contract["dataPointId"])
            else:
                elsewhere.setdefault(series, set()).add(period)
    for entry in _bls_api_docket_entries():
        assert entry["releaseDates"]
        overlap = set(entry["releaseDates"]) & elsewhere.get(entry["series"], set())
        assert not overlap, (entry["series"], sorted(overlap))
    for (series, period), ids in sorted(own.items()):
        assert len(ids) == 1, (series, period, sorted(ids))
        assert period not in elsewhere.get(series, set()), (series, period)


def test_roller_rolls_only_a_period_with_an_official_date(
    capsys: pytest.CaptureFixture[str],
) -> None:
    entry = next(
        e for e in _bls_api_docket_entries() if e["series"] == "bls.jolts.quits_rate"
    )
    assert roll_docket.target_extras_for_period(entry, "2026-09") is None
    assert "no valid explicit official release date" in capsys.readouterr().err
    extras = roll_docket.target_extras_for_period(entry, "2026-10")
    assert extras is not None
    assert extras["expectedReleaseDate"] == "2026-12-01"
    assert extras["releaseCalendarUrl"] == entry["releaseCalendarUrl"]


# --- Table A-19 ---------------------------------------------------------------

A19_PREFIX = resolve_pending.A19_STEM + "."
A19_SERIES = sorted(series for series in REGISTRABLE if series.startswith(A19_PREFIX))
# Data month -> (the verbatim <table> element of the Internet Archive's capture
# of cpseea19.htm after the release that first printed that month, its
# SHA-256, and BLS's header for the current-month column). Provenance is in
# tests/fixtures/bls_api/README.md.
A19_TABLES = {
    "2026-06": (
        "cpseea19-2026-06-wayback-20260710110509.table.html",
        "3b0c626048d920079f6cde70af947b767bcf291b097fe57be3c5234b38bef607",
        "June<br/>2026",
    ),
    "2026-07": (
        "cpseea19-2026-07-wayback-20260819191418.table.html",
        "0fba99933a44a2d5815e864d2d41fa3d1e3ecab2fec1ae7e2f96e7476ea27e3d",
        "July<br/>2026",
    ),
    "2026-08": (
        "cpseea19-2026-08-wayback-20260904170006.table.html",
        "b3833556f6c72ec716f249e7afc152f17bcbfeb5dde4c9f8a5eb2c7da38d10d1",
        "Aug.<br/>2026",
    ),
}
# The Employment Situation schedule (bls.gov/schedule/news_release/empsit.htm,
# read 2026-09-20) runs through the November 2026 data.
A19_OFFICIAL_DATES = {"2026-10": "2026-11-06", "2026-11": "2026-12-04"}


def _a19_row(series: str) -> str:
    return series[len(A19_PREFIX) :]


def _a19_printed() -> dict[str, dict[str, float]]:
    printed = {}
    for month, (name, digest, header) in A19_TABLES.items():
        raw = (ROOT / "tests" / "fixtures" / "a19" / name).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == digest
        html = raw.decode()
        # The current-month column is this month, so the table is the release
        # that first printed it.
        assert f'id="cps_eande_m19.h.3.3">{header}' in html
        printed[month] = resolve_pending.a19_values_from_html(html)
        assert sorted(printed[month]) == sorted(resolve_pending.A19_ROW_LABELS)
    return printed


def _registered_a19_contracts() -> dict[str, dict]:
    out = {}
    for path in sorted(glob.glob(str(ROOT / "records" / "targets" / "*.json"))):
        for contract in json.loads(pathlib.Path(path).read_text()).get("targets", []):
            if contract["series"].startswith(A19_PREFIX):
                out[contract["dataPointId"]] = contract
    return out


def _a19_docket_entries() -> dict[str, dict]:
    return {
        entry["series"]: entry
        for entry in _bls_api_docket_entries()
        if entry["series"].startswith(A19_PREFIX)
    }


def test_a19_specs_cover_exactly_the_six_docket_rows() -> None:
    assert [_a19_row(s) for s in A19_SERIES] == sorted(resolve_pending.A19_ROW_LABELS)
    ids = {resolve_pending.BLS_API_ADAPTERS[s]["series_id"] for s in A19_SERIES}
    assert len(ids) == 6


def test_each_a19_series_serves_the_figures_table_a19_first_printed() -> None:
    printed = _a19_printed()
    for series in A19_SERIES:
        spec = resolve_pending.BLS_API_ADAPTERS[series]
        rows = _rows(series)
        assert sorted(spec["anchors"]) == sorted(A19_TABLES)
        for month in A19_TABLES:
            # The API serves the table's own integer, in thousands, so every
            # anchor is a first print and not only a settled value.
            assert rows[month]["value"] == printed[month][_a19_row(series)]
            assert spec["anchors"][month] == round(rows[month]["value"] / 1000, 3)
        # Identity: across the three months the series matches its own row
        # and no other.
        matching = {
            row
            for row in resolve_pending.A19_ROW_LABELS
            if all(rows[month]["value"] == printed[month][row] for month in A19_TABLES)
        }
        assert matching == {_a19_row(series)}, series


def test_the_a19_note_does_not_claim_unadjusted_cps_is_never_revised() -> None:
    for series in A19_SERIES:
        note = resolve_pending.BLS_API_ADAPTERS[series]["evidence_notes"]
        assert "normally are not revised" in note and "January 2026" in note
        assert "never" not in note
        raw = json.loads((FIXTURES / CAPTURES[series][0]).read_text())
        january = next(
            row
            for row in raw["Results"]["series"][0]["data"]
            if row["year"] == "2026" and row["period"] == "M01"
        )
        assert "revised to incorporate updated population controls" in json.dumps(
            january
        )


def test_an_a19_row_routes_by_the_registered_adapter() -> None:
    for series in A19_SERIES:
        contract = _contract(series)
        ref = contract["dataPointId"]
        assert _route(ref, {"contract": contract}) == ["bls_api"]
        for adapter in ("generic-url", "alfred-fred"):
            other = copy.deepcopy(contract)
            other["sourceBinding"]["adapter"] = adapter
            assert _route(ref, {"contract": other}) == ["a19"]
        assert _route(ref, None) == ["a19"]


def test_the_eighteen_generic_url_registrations_keep_the_archive_leg() -> None:
    legacy = {
        ref: contract
        for ref, contract in _registered_a19_contracts().items()
        if contract["sourceBinding"]["adapter"] == "generic-url"
    }
    assert len(legacy) == 18
    assert {c["period"] for c in legacy.values()} == {"2026-07", "2026-08", "2026-09"}
    for ref, contract in legacy.items():
        assert _route(ref, {"contract": contract}) == ["a19"]
        # They were never new-registration material and still are not.
        assert "generic-url" in (_refusal(contract) or "")


def test_a19_docket_entries_commit_the_employment_situation_dates() -> None:
    entries = _a19_docket_entries()
    assert sorted(entries) == A19_SERIES
    for entry in entries.values():
        assert entry["releaseCalendarUrl"] == (
            "https://www.bls.gov/schedule/news_release/empsit.htm"
        )
        assert entry["releaseDates"] == A19_OFFICIAL_DATES
        # The docket-to-Ledger unit check accepts millions against the
        # lineage's thousands only under this scale.
        assert entry["extras"]["valueScale"] == 0.001
        assert entry["extras"]["targetUnit"] == "millions"


@pytest.mark.parametrize("series", A19_SERIES)
def test_the_roller_mints_an_a19_target_after_a_generic_url_registration(
    series: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _a19_docket_entries()[series]
    september = next(
        contract
        for contract in _registered_a19_contracts().values()
        if contract["series"] == series and contract["period"] == "2026-09"
    )
    # September is a generic-url registration and gets no second target.
    assert roll_docket.target_extras_for_period(entry, "2026-09") is None
    assert "no valid explicit official release date" in capsys.readouterr().err
    extras = roll_docket.target_extras_for_period(entry, "2026-10")
    assert extras is not None
    # The target roll_docket.main builds: the docket's extras, and a
    # previousTarget copied from the published September forecast, which
    # carries no sourceBinding.
    target = {
        "series": series,
        "period": "2026-10",
        "catalogSlug": roll_docket.format_slug(entry["slug"], "2026-10", "monthly"),
        **extras,
        "previousTarget": {
            "country": "US",
            "unit": september["unit"],
            "dataPointId": september["dataPointId"],
            "resolutionDate": september["sourceBinding"]["expectedReleaseWindow"][
                "end"
            ],
            "resolutionSource": (
                "U.S. Bureau of Labor Statistics Employment Situation, CPS Table A-19"
            ),
            "resolutionSourceUrl": "https://www.bls.gov/web/empsit/cpseea19.htm",
            "period": "2026-09",
        },
    }

    # The roller builds a contract as of today, and October's release date
    # would refuse any day from 2026-11-06 on. Hold today at this test's
    # registration date.
    class FixedDate(dt.date):
        @classmethod
        def today(cls) -> FixedDate:
            return cls(2026, 10, 1)

    monkeypatch.setattr(roll_docket.dt, "date", FixedDate)
    assert roll_docket.roll_execution_plan_refusal(target) is None
    contract = register_targets.build_contract(target, dt.date(2026, 10, 1))
    assert contract["dataPointId"] == f"{series}.2026_10.first_print"
    assert contract["unit"] == "millions" and contract["valueScale"] == 0.001
    binding = contract["sourceBinding"]
    assert binding["adapter"] == resolve_pending.BLS_API_BINDING_ADAPTER
    # The September forecast's Archive page does not widen custody.
    assert binding["allowedHosts"] == ["api.bls.gov"]
    assert binding["expectedReleaseWindow"] == {
        "start": "2026-11-06",
        "end": "2026-11-06",
    }
    assert _refusal(contract) is None
    assert _route(contract["dataPointId"], {"contract": contract}) == ["bls_api"]


def test_resolver_routes_a_registered_a19_target_through_the_real_router(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Unlike _run_main, the router is not replaced: main() must route the
    # reference to the BLS API leg because its registration binds bls-api.
    series = "bls.cps.employed_people_by_occupation.office_administrative_support"
    spec = resolve_pending.BLS_API_ADAPTERS[series]
    contract = register_targets.build_contract(
        _target(series, period="2026-08", release="2026-09-04"), dt.date(2026, 8, 13)
    )
    ref = contract["dataPointId"]
    raw = (FIXTURES / CAPTURES[series][0]).read_bytes()
    rows = resolve_pending.bls_rows_from_payload(raw, spec["series_id"])
    fetched: list[str] = []

    def fetch(series_id: str, start: int, end: int):
        fetched.append(series_id)
        url = resolve_pending.BLS_API_URL.format(series=series_id, start=start, end=end)
        return rows, raw, url, "2026-09-25T13:40:00Z"

    def no_archive(*_args, **_kwargs):
        raise AssertionError("a bls-api registration must not reach the Archive leg")

    log = {
        "entries": [
            {
                "kind": "prediction_recorded",
                "forecastSlug": "slug",
                "resolutionDate": "2026-09-04",
                "unit": "millions",
            }
        ],
        "resolutionLinks": [
            {"status": "pending", "targetFactRef": ref, "forecastSlug": "slug"}
        ],
    }
    monkeypatch.setattr(resolve_pending, "load_thesis_log", lambda _url: log)
    monkeypatch.setattr(
        resolve_pending, "ledger_state", lambda *_args: ("", "blob", "b" * 40)
    )
    monkeypatch.setattr(
        resolve_pending,
        "registration_contracts",
        lambda: {ref: {"targetContentHash": "a" * 64, "contract": contract}},
    )
    monkeypatch.setattr(resolve_pending, "utc_now", lambda: "2026-09-25T13:40:00Z")
    monkeypatch.setattr(resolve_pending, "bls_series_rows", fetch)
    monkeypatch.setattr(resolve_pending.urllib.request, "urlopen", no_archive)
    monkeypatch.setattr(sys, "argv", ["resolve_pending.py", "--dry-run"])
    assert resolve_pending.main() == 0
    out = capsys.readouterr().out
    assert f"resolve {ref} -> 16.154 millions" in out
    assert fetched == ["LNU02032207"]


# --- the Chronicle unit guard -------------------------------------------------

# The one June 2026 observation Chronicle holds for the production row, copied
# byte for byte from PolicyEngine/chronicle@3dd95a0d (branch
# codex/thesis-ledger-facts), ledger/official_observations.jsonl.
CHRONICLE_JUNE_ROW = (
    ROOT / "tests" / "fixtures" / "a19" / ("chronicle-production-june-2026-row.jsonl")
)
PRODUCTION = "bls.cps.employed_people_by_occupation.production"


def _chronicle_june_row() -> dict:
    raw = CHRONICLE_JUNE_ROW.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == (
        "199a0a41a692eb0a4d158ad72f6157791924d544785cd3b31978bc6b5ad7e567"
    )
    (row,) = [json.loads(line) for line in raw.decode().splitlines()]
    return row


def test_the_guard_refuses_a_fact_chronicle_would_hold_in_two_units() -> None:
    june = _chronicle_june_row()
    assert june["measure"]["unit"] == "thousands"
    spec = resolve_pending.BLS_API_ADAPTERS[PRODUCTION]
    refusal = resolve_pending.bls_ledger_unit_conflict([june], PRODUCTION, spec)
    assert refusal is not None and "['thousands']" in refusal
    assert "'millions'" in refusal
    # Every A-19 row has the same June observation shape, and every A-19 spec
    # emits millions.
    for series in A19_SERIES:
        row = copy.deepcopy(june)
        row["source_record_id"] = f"{series}.june_2026.first_print"
        row["measure"]["concept"] = f"{series}.june_2026"
        spec = resolve_pending.BLS_API_ADAPTERS[series]
        assert resolve_pending.bls_ledger_unit_conflict([row], series, spec)


def _versioned(row: dict, version: str, supersedes: str | None = None) -> dict:
    out = copy.deepcopy(row)
    out["assertionVersion"] = {"id": version}
    if supersedes:
        out["assertionVersion"]["supersedes"] = supersedes
    return out


def test_the_guard_follows_chronicles_supersede_links() -> None:
    june = _chronicle_june_row()
    assert "assertionVersion" not in june  # written before versioning
    spec = resolve_pending.BLS_API_ADAPTERS[PRODUCTION]
    counted = copy.deepcopy(june)
    counted["value"] = 7759000
    counted["measure"]["unit"] = "count"

    def verdict(rows: list[dict]) -> str | None:
        return resolve_pending.bls_ledger_unit_conflict(rows, PRODUCTION, spec)

    # A later row with the same record id replaces nothing: Chronicle keeps
    # both, so the thousands row still counts.
    assert verdict([june, counted])
    # A row written before versioning drops out once a link names its av2
    # content address, as the append gate addresses it (chronicle#306 taught
    # the generator the same), and keeps counting for any other link.
    address = resolve_pending.assertion_version(june)["id"]
    assert verdict([june, _versioned(counted, "v2", supersedes="content-address")])
    assert verdict([june, _versioned(counted, "v2", supersedes=address)]) is None
    # A versioned row drops out once a link names it, whatever record id or
    # concept the replacement carries (a split).
    v1 = _versioned(june, "v1")
    assert verdict([v1])
    assert verdict([v1, _versioned(counted, "v2", supersedes="v1")]) is None
    split = _versioned(counted, "v2", supersedes="v1")
    split["source_record_id"] = "another.series.june_2026.first_print"
    split["measure"]["concept"] = "another.series.june_2026"
    split["measure"]["unit"] = "thousands"
    assert verdict([v1, split]) is None


def test_the_guard_passes_a_lineage_in_a_unit_with_no_base_form() -> None:
    # A series whose unit holds no scale stores the unit it emits.
    stem = "bls.cps.unemployment_rate"
    spec = resolve_pending.BLS_API_ADAPTERS[stem]
    row = copy.deepcopy(_chronicle_june_row())
    row["source_record_id"] = f"{stem}.june_2026.first_print"
    row["measure"]["concept"] = f"{stem}.june_2026"
    row["measure"]["unit"] = "percent"
    assert resolve_pending.bls_ledger_unit_conflict([row], stem, spec) is None


def test_the_guard_compares_the_unit_chronicle_stores() -> None:
    # The resolver stores a millions spec's fact in count, so the June row
    # restated in count is the same unit and the row still in thousands is not.
    june = _chronicle_june_row()
    spec = resolve_pending.BLS_API_ADAPTERS[PRODUCTION]
    (line,) = CHRONICLE_JUNE_ROW.read_bytes().decode().splitlines()
    restated, _ = resolve_pending.restatement_row(
        june,
        line,
        run_dir=resolve_pending.resolution_run_dir("2026-11-04T00:00:00Z"),
        retrieved_at="2026-11-04T00:00:00Z",
        ledger_repo_sha="f" * 40,
    )
    assert restated["measure"]["unit"] == "count"
    assert restated["value"] == resolve_pending.ledger_units.to_base(
        june["value"], "thousands"
    )

    def verdict(rows: list[dict]) -> str | None:
        return resolve_pending.bls_ledger_unit_conflict(rows, PRODUCTION, spec)

    assert verdict([june, restated]) is None
    refusal = verdict([june])
    assert refusal is not None and "['thousands']" in refusal
    assert "this spec emits 'millions', which Chronicle stores as 'count'" in refusal


def _restated_june_ledger() -> str:
    (line,) = CHRONICLE_JUNE_ROW.read_bytes().decode().splitlines()
    restated, _ = resolve_pending.restatement_row(
        _chronicle_june_row(),
        line,
        run_dir=resolve_pending.resolution_run_dir("2026-11-04T00:00:00Z"),
        retrieved_at="2026-11-04T00:00:00Z",
        ledger_repo_sha="f" * 40,
    )
    return f"{line}\n{resolve_pending.ledger_line(restated)}\n"


def _append_through_main(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    root: pathlib.Path,
    ledger: str,
    *,
    exit_code: int = 0,
) -> tuple[dict, str]:
    """The row ``main()`` appends for an August A-19 print, and its stdout."""
    updates: list[str] = []

    def propose(*args: object, **_kwargs: object) -> str:
        updates.append(str(args[3]))
        return "e" * 40

    monkeypatch.setattr(resolve_pending, "ROOT", root)
    monkeypatch.setattr(resolve_pending, "propose_ledger_append", propose)
    # Chronicle's catalog generator is not what these tests read.
    monkeypatch.setattr(
        resolve_pending, "ledger_catalog_refusals", lambda *_a, **_k: {}
    )
    _, out = _run_main(
        monkeypatch,
        capsys,
        series=PRODUCTION,
        period="2026-08",
        release="2026-09-04",
        now="2026-09-25T13:40:00Z",
        ledger=ledger,
        dry_run=False,
        exit_code=exit_code,
    )
    (update,) = updates
    assert update.startswith(ledger)
    (appended,) = update[len(ledger) :].splitlines()
    return json.loads(appended), out


def test_main_stores_base_units(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: pathlib.Path,
) -> None:
    # The June row still reads thousands in the raw file, and its restatement
    # is what is current, so the guard passes and the writer converts.
    row, out = _append_through_main(
        monkeypatch, capsys, tmp_path, _restated_june_ledger()
    )
    assert "LEDGER UNIT CONFLICT" not in out
    assert row["measure"]["unit"] == "count"
    assert row["source"]["recorded_unit"] == "millions"
    assert row["value"] == resolve_pending.ledger_units.to_base(
        row["source"]["recorded_value"], "millions"
    )


def test_a_daily_run_rebuilds_a_restatement_run_that_never_reached_thesis(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: pathlib.Path,
) -> None:
    # The restatement merged into Chronicle, then its marker commit failed, so
    # no record here holds its archive. The next daily run with pending work
    # rebuilds that run and prints "restored", which makes the workflow commit
    # and publish it, and still appends its own row.
    row, out = _append_through_main(
        monkeypatch, capsys, tmp_path, _restated_june_ledger()
    )
    run_dir = resolve_pending.resolution_run_dir("2026-11-04T00:00:00Z")
    assert (
        f"restored {run_dir.relative_to(tmp_path).as_posix()}, the records of a "
        "restatement run that never reached Thesis"
    ) in out.splitlines()
    (line,) = CHRONICLE_JUNE_ROW.read_bytes().decode().splitlines()
    (archive,) = (run_dir / "responses").iterdir()
    assert archive.read_bytes() == gzip.compress(line.encode(), mtime=0)
    verify_run(run_dir)
    assert row["measure"]["unit"] == "count"


def test_a_records_fault_costs_the_daily_run_no_resolution(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: pathlib.Path,
) -> None:
    # A run directory that exists in part is a records fault: rebuilding it
    # would mix bytes this run wrote with bytes it did not. The daily run says
    # so, still appends its own row, and exits EXIT_REFUSED_ROWS, so the
    # workflow publishes that row and then fails the job.
    monkeypatch.setattr(resolve_pending, "ROOT", tmp_path)
    run_dir = resolve_pending.resolution_run_dir("2026-11-04T00:00:00Z")
    run_dir.mkdir(parents=True)
    row, out = _append_through_main(
        monkeypatch,
        capsys,
        tmp_path,
        _restated_june_ledger(),
        exit_code=resolve_pending.EXIT_REFUSED_ROWS,
    )
    fault = (
        f"{run_dir.relative_to(tmp_path).as_posix()} lacks 1 restatement "
        "archive(s); refusing to rebuild a run directory in part"
    )
    lines = out.splitlines()
    assert f"{resolve_pending.RESTORE_REFUSED} {fault}" in lines
    assert (
        "1 RESTORE REFUSED fault(s) above kept the run from rebuilding a "
        "restatement run's records; fix what each names, and the next run with "
        "pending work rebuilds them"
    ) in lines
    # Printed once: an indented copy would read as a verdict on a target.
    assert [line for line in lines if fault in line] == [
        f"{resolve_pending.RESTORE_REFUSED} {fault}"
    ]
    assert not any(line.startswith("restored") for line in lines)
    assert row["measure"]["unit"] == "count"
    # The partial directory is left for a person to fix.
    assert list(run_dir.iterdir()) == []


def test_a_daily_dry_run_names_the_restatement_run_it_would_rebuild(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: pathlib.Path,
) -> None:
    monkeypatch.setattr(resolve_pending, "ROOT", tmp_path)
    monkeypatch.setattr(
        resolve_pending, "ledger_catalog_refusals", lambda *_a, **_k: {}
    )
    _, out = _run_main(
        monkeypatch,
        capsys,
        series=PRODUCTION,
        period="2026-08",
        release="2026-09-04",
        now="2026-09-25T13:40:00Z",
        ledger=_restated_june_ledger(),
    )
    assert "dry-run: would restore records/resolutions/2026-11-04/" in out
    assert not any(line.startswith("restored") for line in out.splitlines())
    assert not resolve_pending.resolution_run_dir("2026-11-04T00:00:00Z").exists()


def _partial_restatement_run() -> pathlib.Path:
    """The restated June row's run directory, made empty: a records fault."""
    run_dir = resolve_pending.resolution_run_dir("2026-11-04T00:00:00Z")
    run_dir.mkdir(parents=True)
    return run_dir


def _restore_refusals(out: str) -> list[str]:
    prefix = f"{resolve_pending.RESTORE_REFUSED} "
    return [line[len(prefix) :] for line in out.splitlines() if line.startswith(prefix)]


def test_a_restore_fault_reds_a_run_with_nothing_new_to_record(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: pathlib.Path,
) -> None:
    # November's print is not out, so the run fetches and appends nothing.
    # The fault alone must still end it red, or no issue would name it.
    # The run's day is pinned to its own `now`, so the December release stays
    # ahead of it whatever the date the suite runs on.
    monkeypatch.setattr(resolve_pending, "ROOT", tmp_path)
    monkeypatch.setattr(resolve_pending, "local_today", lambda: dt.date(2026, 9, 25))
    run_dir = _partial_restatement_run()
    monkeypatch.setattr(
        resolve_pending,
        "propose_ledger_append",
        lambda *_a, **_k: pytest.fail("a run with nothing new proposed an append"),
    )
    _, out = _run_main(
        monkeypatch,
        capsys,
        series=PRODUCTION,
        period="2026-11",
        release="2026-12-04",
        now="2026-09-25T13:40:00Z",
        fetch_allowed=False,
        ledger=_restated_june_ledger(),
        dry_run=False,
        exit_code=resolve_pending.EXIT_REFUSED_ROWS,
    )
    assert "nothing new to record" in out.splitlines()
    (fault,) = _restore_refusals(out)
    assert fault.endswith("refusing to rebuild a run directory in part")
    assert list(run_dir.iterdir()) == []


def test_a_restore_fault_reds_a_daily_dry_run(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: pathlib.Path,
) -> None:
    # A dry run says what the daily run would do, so the same fault reds it.
    monkeypatch.setattr(resolve_pending, "ROOT", tmp_path)
    run_dir = _partial_restatement_run()
    monkeypatch.setattr(
        resolve_pending, "ledger_catalog_refusals", lambda *_a, **_k: {}
    )
    _, out = _run_main(
        monkeypatch,
        capsys,
        series=PRODUCTION,
        period="2026-08",
        release="2026-09-04",
        now="2026-09-25T13:40:00Z",
        ledger=_restated_june_ledger(),
        exit_code=resolve_pending.EXIT_REFUSED_ROWS,
    )
    assert "dry-run: would append 1 row(s)" in out.splitlines()
    (fault,) = _restore_refusals(out)
    assert fault.endswith("refusing to rebuild a run directory in part")
    assert list(run_dir.iterdir()) == []


def test_a_custody_fault_in_a_rebuild_costs_the_daily_run_no_resolution(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: pathlib.Path,
) -> None:
    # A rebuilt run that fails custody (a rule the old run no longer meets,
    # say) is a records fault too. The rebuild removes what it wrote, and the
    # run appends its own row, whose run passes custody, then exits
    # EXIT_REFUSED_ROWS.
    monkeypatch.setattr(resolve_pending, "ROOT", tmp_path)
    restated = resolve_pending.resolution_run_dir("2026-11-04T00:00:00Z")
    verified: list[pathlib.Path] = []

    def verify(run_dir: pathlib.Path) -> object:
        verified.append(run_dir)
        if run_dir == restated:
            raise CustodyError("a rule the rebuilt run does not meet")
        return verify_run(run_dir)

    monkeypatch.setattr(resolve_pending, "verify_run", verify)
    row, out = _append_through_main(
        monkeypatch,
        capsys,
        tmp_path,
        _restated_june_ledger(),
        exit_code=resolve_pending.EXIT_REFUSED_ROWS,
    )
    assert _restore_refusals(out) == ["a rule the rebuilt run does not meet"]
    assert not any(line.startswith("restored") for line in out.splitlines())
    assert not restated.exists()
    # The rebuild ran custody first, then the run's own records passed it.
    assert verified[0] == restated and len(verified) == 2
    assert row["measure"]["unit"] == "count"


def test_a_restatement_that_leaves_a_scaled_row_current_is_reported_then_stops(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: pathlib.Path,
) -> None:
    # Its supersedes names no row, so the June row stays current in thousands.
    # The rebuild's fault prints first, and the guard then stops the run: a new
    # row in base units would give that series a second unit.
    june, restated = _restated_june_rows()
    restated["assertionVersion"]["supersedes"] = "av2:" + "0" * 64
    with pytest.raises(
        resolve_pending.ledger_units.LedgerUnitError, match="carry a scale word"
    ):
        _append_through_main(
            monkeypatch,
            capsys,
            tmp_path,
            f"{json.dumps(june)}\n{json.dumps(restated)}\n",
        )
    assert _restore_refusals(capsys.readouterr().out) == [
        "line 2 restates a row no earlier line holds"
    ]


@pytest.mark.parametrize(
    "retrieved_at",
    [
        "/2026-11-04T00:00:00Z",
        "../2026-11-04T00:00:00Z",
        "2026-11-04T00:00:00Z/../..",
        "2026-11-04T00:00:00",
        "2026-11-04T00:00:00+00:00",
        "2026-11-04T00:00:00.5Z",
        "2026-11-04 00:00:00Z",
        "\u0662026-11-04T00:00:00Z",
        20261104,
        None,
    ],
)
def test_a_restatement_whose_retrieved_at_names_no_run_directory_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, retrieved_at: object
) -> None:
    # The run directory comes from retrievedAt, so only the shape utc_now
    # stamps may name one. "/2026-11-04T00:00:00Z" named a directory outside
    # the repository, and the refusal then died on a ValueError the daily
    # run does not catch.
    monkeypatch.setattr(resolve_pending, "ROOT", tmp_path)
    june_line, restated_line = _restated_june_ledger().splitlines()
    row = json.loads(restated_line)
    row["retrievedAt"] = retrieved_at
    with pytest.raises(resolve_pending.ledger_units.LedgerUnitError) as info:
        resolve_pending.restore_restatement_runs(
            [june_line, json.dumps(row)], ledger_repo="o/r", ledger_branch="b"
        )
    assert str(info.value) == (
        f"line 2 has retrievedAt {retrieved_at!r}, which names no run directory"
    )
    assert list(tmp_path.iterdir()) == []


def _restated_june_rows() -> tuple[dict, dict]:
    june_line, restated_line = _restated_june_ledger().splitlines()
    return json.loads(june_line), json.loads(restated_line)


def _with_record_id(
    june: dict, restated: dict, record_id: object, *, rearchive: bool
) -> None:
    """Give both rows the id, and the restatement the June row's new id and,
    with ``rearchive``, the archive the new id rebuilds to."""
    june["source_record_id"] = restated["source_record_id"] = record_id
    restated["assertionVersion"]["supersedes"] = resolve_pending.effective_assertion_id(
        june
    )
    if rearchive:
        restated["responseArchive"], _ = resolve_pending.response_archive_reference(
            resolve_pending.resolution_run_dir(restated["retrievedAt"]),
            series_id=str(record_id),
            vintage=str(restated["sourceVintage"]),
            raw=json.dumps(june).encode("utf-8"),
            extension="json",
        )


def _archive_name(restated: dict) -> str:
    return pathlib.PurePosixPath(restated["responseArchive"]["path"]).name


ELSEWHERE = "would put its archive in another directory"
MISSHAPEN = [
    "absolute record id",
    "record id with a directory",
    "vintage with a directory",
    "record id that is not text",
    "no vintage",
    "no ledger sha",
    "NUL in the archive name",
    "archive name past 255 bytes",
    "archive name that is not UTF-8",
    "archive named ..",
    "target hash that is not text",
    "target hash that is not UTF-8",
    "supersedes that is not text",
    "record id holding a surrogate",
]


def _misshapen(kind: str, june: dict, restated: dict) -> str:
    """Give the June restatement a shape the rebuild cannot use; its fault."""
    if kind == "absolute record id":
        _with_record_id(june, restated, "/abs/x", rearchive=False)
        return f"line 2 has source_record_id '/abs/x', whose '/' {ELSEWHERE}"
    if kind == "record id with a directory":
        _with_record_id(june, restated, "a/b", rearchive=False)
        return f"line 2 has source_record_id 'a/b', whose '/' {ELSEWHERE}"
    if kind == "vintage with a directory":
        restated["sourceVintage"] = "2026/06"
        return f"line 2 has sourceVintage '2026/06', whose '/' {ELSEWHERE}"
    if kind == "record id that is not text":
        _with_record_id(june, restated, 7, rearchive=False)
        return "line 2 has source_record_id 7, which is not text"
    if kind == "no vintage":
        del restated["sourceVintage"]
        return "line 2 has sourceVintage None, which is not text"
    if kind == "no ledger sha":
        del restated["ledgerRepoSha"]
        return "line 2 has ledgerRepoSha None, which is not text"
    if kind == "NUL in the archive name":
        _with_record_id(june, restated, "x\x00y", rearchive=True)
        name = _archive_name(restated)
        return f"line 2 archives {name!r}, a name that holds a NUL byte"
    if kind == "archive name past 255 bytes":
        _with_record_id(june, restated, "a" * 300, rearchive=True)
        name = _archive_name(restated)
        return (
            f"line 2 archives {name!r}, a name that runs to {len(name)} bytes, "
            "past the 255 one file name may hold"
        )
    if kind == "target hash that is not text":
        restated["targetContentHash"] = float("inf")
        return "line 2 has targetContentHash inf, which is not text"
    if kind == "target hash that is not UTF-8":
        restated["targetContentHash"] = chr(0xD800)
        return f"line 2 has targetContentHash {chr(0xD800)!r}, which is not valid UTF-8"
    if kind == "supersedes that is not text":
        restated["assertionVersion"]["supersedes"] = 7
        return "line 2 has assertionVersion.supersedes 7, which is not text"
    if kind == "record id holding a surrogate":
        _with_record_id(june, restated, chr(0xD800), rearchive=False)
        reference, _ = resolve_pending.response_archive_reference(
            resolve_pending.resolution_run_dir(restated["retrievedAt"]),
            series_id=chr(0xD800),
            vintage=restated["sourceVintage"],
            raw=json.dumps(june).encode("utf-8"),
            extension="json",
        )
        return (
            f"the rebuilt archive of {chr(0xD800)!r} is {reference}, not the "
            f"{restated['responseArchive']} its row names"
        )
    run = pathlib.PurePosixPath(restated["responseArchive"]["path"]).parent
    if kind == "archive named ..":
        restated["responseArchive"]["path"] = f"{run}/.."
        return "line 2 archives '..', a name that means a directory"
    assert kind == "archive name that is not UTF-8"
    name = chr(0xD800) + ".json.gz"
    restated["responseArchive"]["path"] = f"{run}/{name}"
    return f"line 2 archives {name!r}, a name that is not valid UTF-8"


@pytest.mark.parametrize("kind", MISSHAPEN)
def test_a_rebuild_refuses_a_restatement_it_could_not_use_before_it_writes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, kind: str
) -> None:
    # Chronicle would have to hold a hand-made row for any of these: the
    # writer stamps sourceVintage and ledgerRepoSha itself, and raises on the
    # record ids and vintages that would name a bad archive (below). The
    # rebuild refuses each as a ledger fault before it writes a file, rather
    # than stop the daily run with an error that run does not catch.
    monkeypatch.setattr(resolve_pending, "ROOT", tmp_path)
    june, restated = _restated_june_rows()
    fault = _misshapen(kind, june, restated)
    with pytest.raises(resolve_pending.ledger_units.LedgerUnitError) as info:
        resolve_pending.restore_restatement_runs(
            [json.dumps(june), json.dumps(restated)],
            ledger_repo="o/r",
            ledger_branch="b",
        )
    assert str(info.value) == fault
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "kind",
    [
        "absolute record id",
        "NUL in the archive name",
        "no ledger sha",
        "target hash that is not text",
        "record id holding a surrogate",
    ],
)
def test_a_misshapen_restatement_costs_the_daily_run_no_resolution(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: pathlib.Path,
    kind: str,
) -> None:
    monkeypatch.setattr(resolve_pending, "ROOT", tmp_path)
    june, restated = _restated_june_rows()
    fault = _misshapen(kind, june, restated)
    row, out = _append_through_main(
        monkeypatch,
        capsys,
        tmp_path,
        f"{json.dumps(june)}\n{json.dumps(restated)}\n",
        exit_code=resolve_pending.EXIT_REFUSED_ROWS,
    )
    lines = out.splitlines()
    assert [
        line for line in lines if line.startswith(resolve_pending.RESTORE_REFUSED)
    ] == [f"{resolve_pending.RESTORE_REFUSED} {fault}"]
    assert not any(line.startswith("restored") for line in lines)
    assert not resolve_pending.resolution_run_dir(restated["retrievedAt"]).exists()
    # The run still appends the August print it came for.
    assert row["source_record_id"] != restated["source_record_id"]
    assert row["measure"]["unit"] == "count"


@pytest.mark.parametrize(
    ("record_id", "vintage"),
    [("/abs/x", None), ("a/b", None), ("a" * 300, None), (None, "2026/06")],
)
def test_the_writer_refuses_a_restatement_the_rebuild_would_refuse(
    record_id: str | None, vintage: str | None
) -> None:
    (line,) = CHRONICLE_JUNE_ROW.read_bytes().decode().splitlines()
    prior = _chronicle_june_row()
    if record_id is not None:
        prior["source_record_id"] = record_id
    if vintage is not None:
        prior["sourceVintage"] = vintage
    run_dir = resolve_pending.resolution_run_dir("2026-11-04T00:00:00Z")
    with pytest.raises(resolve_pending.ledger_units.LedgerUnitError) as info:
        resolve_pending.restatement_row(
            prior,
            line,
            run_dir=run_dir,
            retrieved_at="2026-11-04T00:00:00Z",
            ledger_repo_sha="f" * 40,
        )
    named = prior["source_record_id"]
    if vintage is not None:
        assert str(info.value) == (
            f"{named!r} has sourceVintage {vintage!r}, whose '/' {ELSEWHERE}"
        )
    elif "/" in named:
        assert str(info.value) == (
            f"{named!r} has source_record_id {named!r}, whose '/' {ELSEWHERE}"
        )
    else:
        reference, _ = resolve_pending.response_archive_reference(
            run_dir,
            series_id=named,
            vintage=str(prior.get("sourceVintage") or prior["observed_at"]),
            raw=line.encode("utf-8"),
            extension="json",
        )
        name = pathlib.PurePosixPath(reference["path"]).name
        assert str(info.value) == (
            f"{named!r} would archive as {name!r}, a name that runs to "
            f"{len(name)} bytes, past the 255 one file name may hold"
        )


@pytest.mark.parametrize("sha", [None, 7, chr(0xD800)])
def test_the_writer_refuses_a_ledger_sha_the_rebuild_would_refuse(sha: object) -> None:
    (line,) = CHRONICLE_JUNE_ROW.read_bytes().decode().splitlines()
    with pytest.raises(
        resolve_pending.ledger_units.LedgerUnitError, match="ledgerRepoSha"
    ):
        resolve_pending.restatement_row(
            _chronicle_june_row(),
            line,
            run_dir=resolve_pending.resolution_run_dir("2026-11-04T00:00:00Z"),
            retrieved_at="2026-11-04T00:00:00Z",
            ledger_repo_sha=sha,
        )


@pytest.mark.parametrize(
    ("name", "fault"),
    [
        ("a" * 255, None),
        ("\u00e9" * 127 + "a", None),
        ("a" * 256, "runs to 256 bytes, past the 255 one file name may hold"),
        ("\u00e9" * 128, "runs to 256 bytes, past the 255 one file name may hold"),
        ("x\x00y", "holds a NUL byte"),
        (chr(0xD800), "is not valid UTF-8"),
        ("..", "means a directory"),
    ],
)
def test_a_file_name_fault_counts_the_bytes_a_file_system_counts(
    name: str, fault: str | None
) -> None:
    assert resolve_pending._file_name_fault(name) == fault


def _restated_record(record_id: str, stamp: str) -> tuple[str, dict]:
    """A ledger line for this record and the writer's restatement of it."""
    prior = _chronicle_june_row()
    prior["source_record_id"] = record_id
    line = json.dumps(prior)
    restated, _ = resolve_pending.restatement_row(
        prior,
        line,
        run_dir=resolve_pending.resolution_run_dir(stamp),
        retrieved_at=stamp,
        ledger_repo_sha="f" * 40,
    )
    return line, restated


# The fields of a restatement the rebuild reads. "archive name" replaces the
# last part of the archive's path, to reach the file-name checks.
_REBUILD_READS = (
    "source_record_id",
    "sourceVintage",
    "ledgerRepoSha",
    "retrievedAt",
    "targetContentHash",
    "responseArchive",
    "responseArchive.path",
    "responseArchive.sha256",
    "responseArchive.gzipBytes",
    "assertionVersion.supersedes",
    "archive name",
)
# The generated text stays in the Latin blocks: APFS refuses some code points
# Unicode leaves unassigned (EILSEQ), which the workflow's Linux runner accepts,
# so wider text would fail only where no rebuild runs. "\u00e9" * 130 names a
# file under 255 characters and over 255 bytes.
_JUNK = st.one_of(
    st.sampled_from(
        [
            "/abs/x",
            "a/b",
            "..",
            "",
            "x\x00y",
            "a" * 300,
            "\u00e9" * 130,
            chr(0xD800),
            "2026-07-02",
            "a" * 40,
            None,
            True,
            7,
            10**400,
            float("inf"),
            float("nan"),
            [],
            {},
        ]
    ),
    st.text(st.characters(max_codepoint=0x024F), max_size=40),
    st.integers(),
)


def _spoil(row: dict, field: str, value: object) -> None:
    if field == "archive name":
        archive = row["responseArchive"]
        if isinstance(archive, dict) and isinstance(archive.get("path"), str):
            run = pathlib.PurePosixPath(archive["path"]).parent
            archive["path"] = f"{run}/{value}"
        return
    *parents, leaf = field.split(".")
    target = row
    for parent in parents:
        target = target[parent]
    if isinstance(target, dict):
        # A copy: sampled_from hands out one shared object, and a later spoil
        # may write into this one.
        target[leaf] = copy.deepcopy(value)


@settings(max_examples=200, deadline=None)
@given(spoils=st.lists(st.tuples(st.sampled_from(_REBUILD_READS), _JUNK), max_size=3))
@example(spoils=[])
def test_a_rebuild_writes_every_run_inside_it_or_refuses_and_writes_nothing(
    spoils: list[tuple[str, object]],
) -> None:
    # Whatever the fields it reads hold in the later of two runs, the rebuild
    # writes both runs, every file inside them, or refuses with a fault the
    # daily run catches (LedgerUnitError or CustodyError) and leaves no file
    # from either run. Two untouched runs must rebuild.
    with (
        tempfile.TemporaryDirectory() as tmp,
        mock.patch.object(resolve_pending, "ROOT", pathlib.Path(tmp)),
    ):
        root = pathlib.Path(tmp)
        first_line, first = _restated_record("bls.ok-1", "2026-11-04T00:00:00Z")
        second_line, second = _restated_record("bls.ok-2", "2026-11-05T00:00:00Z")
        runs = [
            resolve_pending.resolution_run_dir(row["retrievedAt"])
            for row in (first, second)
        ]
        for field, value in spoils:
            _spoil(second, field, value)
        try:
            rebuilt = resolve_pending.restore_restatement_runs(
                [first_line, json.dumps(first), second_line, json.dumps(second)],
                ledger_repo="o/r",
                ledger_branch="b",
            )
        except (resolve_pending.ledger_units.LedgerUnitError, CustodyError):
            assert spoils, "the rebuild refused two untouched runs"
            assert [path for path in root.rglob("*") if path.is_file()] == []
        else:
            assert rebuilt == runs
            written = [path for path in root.rglob("*") if path.is_file()]
            assert len(written) == 6
            assert all(any(run in path.parents for run in runs) for path in written)


# What the writer carries from the row it restates into the fields the rebuild
# reads. A row with no sourceVintage takes its observed_at.
_WRITER_CARRIES = (
    "source_record_id",
    "sourceVintage",
    "observed_at",
    "targetContentHash",
    "assertionVersion.id",
)


@settings(max_examples=200, deadline=None)
@given(spoils=st.lists(st.tuples(st.sampled_from(_WRITER_CARRIES), _JUNK), max_size=3))
@example(spoils=[])
@example(spoils=[("targetContentHash", 7)])
@example(spoils=[("assertionVersion.id", chr(0xD800))])
@example(spoils=[("observed_at", float("inf"))])
def test_a_run_the_writer_finishes_rebuilds_from_its_rows_to_the_byte(
    spoils: list[tuple[str, object]],
) -> None:
    # Whatever the row it restates holds in those fields, the writer refuses
    # with a fault its run reports, or the rebuild reproduces the writer's run
    # from the ledger's lines, byte for byte. An untouched row must rebuild.
    stamp = "2026-11-04T00:00:00Z"
    with (
        tempfile.TemporaryDirectory() as tmp,
        mock.patch.object(resolve_pending, "ROOT", pathlib.Path(tmp)),
    ):
        prior = _chronicle_june_row()
        prior["assertionVersion"] = {"id": "av2:prior", "supersedes": None}
        for field, value in spoils:
            _spoil(prior, field, value)
        line = json.dumps(prior)
        run_dir = resolve_pending.resolution_run_dir(stamp)

        def restate() -> tuple[dict, bytes]:
            return resolve_pending.restatement_row(
                prior,
                line,
                run_dir=run_dir,
                retrieved_at=stamp,
                ledger_repo_sha="f" * 40,
            )

        try:
            resolve_pending.assertion_version(dict(prior))
        except ValueError:
            # The writer content-addresses the row it writes, so a field no
            # content address can hold stops its run there, before any write.
            with pytest.raises(ValueError):
                restate()
            return
        try:
            restated, compressed = restate()
            archive = resolve_pending.ROOT / restated["responseArchive"]["path"]
            archive.parent.mkdir(parents=True)
            archive.write_bytes(compressed)
            resolve_pending.finalize_resolution_manifest(
                run_dir,
                resolve_pending.restatement_manifest(
                    [restated], ledger_repo="o/r", ledger_branch="b"
                ),
            )
        except (resolve_pending.ledger_units.LedgerUnitError, CustodyError):
            assert spoils, "the writer refused an untouched row"
            return

        def files() -> dict[pathlib.Path, bytes]:
            return {p: p.read_bytes() for p in run_dir.rglob("*") if p.is_file()}

        written = files()
        shutil.rmtree(run_dir)
        rebuilt = resolve_pending.restore_restatement_runs(
            [line, resolve_pending.ledger_line(restated)],
            ledger_repo="o/r",
            ledger_branch="b",
        )
        assert rebuilt == [run_dir]
        assert files() == written


@pytest.mark.parametrize(
    "fault", ["archive differs", "run in part", "manifest refused", "disk full"]
)
def test_a_fault_in_a_later_run_leaves_no_earlier_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, fault: str
) -> None:
    monkeypatch.setattr(resolve_pending, "ROOT", tmp_path)
    first_line, first = _restated_record("bls.ok-1", "2026-11-04T00:00:00Z")
    second_line, second = _restated_record("bls.ok-2", "2026-11-05T00:00:00Z")
    second_run = resolve_pending.resolution_run_dir(second["retrievedAt"])
    # A run this call did not write, in the dated directory of one it did.
    sibling = (
        second_run.parent / "2026-11-05t09-00-00z-resolve-pending" / "manifest.json"
    )
    sibling.parent.mkdir(parents=True)
    sibling.write_text("{}")
    kept: list[pathlib.Path] = []
    if fault == "disk full":
        write_bytes = pathlib.Path.write_bytes
        calls: list[pathlib.Path] = []

        def full_on_the_second(path: pathlib.Path, data: bytes) -> int:
            calls.append(path)
            if len(calls) == 2:
                raise OSError(28, "No space left on device")
            return write_bytes(path, data)

        monkeypatch.setattr(pathlib.Path, "write_bytes", full_on_the_second)
    elif fault == "archive differs":
        second["responseArchive"]["gzipBytes"] += 1
    elif fault == "run in part":
        second_run.mkdir(parents=True)
        kept.append(second_run / "stray")
        kept[0].write_text("x")
    else:
        finalize = resolve_pending.finalize_resolution_manifest

        def refuse_the_second(run_dir: pathlib.Path, manifest: dict) -> dict:
            if run_dir == second_run:
                raise CustodyError("refused")
            return finalize(run_dir, manifest)

        monkeypatch.setattr(
            resolve_pending, "finalize_resolution_manifest", refuse_the_second
        )
    with pytest.raises(
        (resolve_pending.ledger_units.LedgerUnitError, CustodyError, OSError)
    ):
        resolve_pending.restore_restatement_runs(
            [first_line, json.dumps(first), second_line, json.dumps(second)],
            ledger_repo="o/r",
            ledger_branch="b",
        )
    left = {path for path in tmp_path.rglob("*") if path.is_file()}
    assert left == {sibling, *kept}


def _stuck_rmtree(monkeypatch: pytest.MonkeyPatch, *stuck: pathlib.Path) -> None:
    """Leave each of ``stuck`` in place on rmtree, as a file system refusing
    it would."""
    rmtree = shutil.rmtree

    def leave_it(path: object, *args: object, **kwargs: object) -> None:
        if pathlib.Path(str(path)) in stuck:
            return None
        return rmtree(path, *args, **kwargs)

    monkeypatch.setattr(resolve_pending.shutil, "rmtree", leave_it)


def _two_restated_runs() -> tuple[list[str], pathlib.Path, pathlib.Path]:
    """A ledger of two restatements in two runs, and those runs' directories."""
    first_line, first = _restated_record("bls.ok-1", "2026-11-04T00:00:00Z")
    second_line, second = _restated_record("bls.ok-2", "2026-11-05T00:00:00Z")
    return (
        [first_line, json.dumps(first), second_line, json.dumps(second)],
        resolve_pending.resolution_run_dir(first["retrievedAt"]),
        resolve_pending.resolution_run_dir(second["retrievedAt"]),
    )


def _refuse_custody_of(
    monkeypatch: pytest.MonkeyPatch, refused: pathlib.Path, reason: str
) -> None:
    finalize = resolve_pending.finalize_resolution_manifest

    def refuse(run_dir: pathlib.Path, manifest: dict) -> dict:
        if run_dir == refused:
            raise CustodyError(reason)
        return finalize(run_dir, manifest)

    monkeypatch.setattr(resolve_pending, "finalize_resolution_manifest", refuse)


@pytest.mark.parametrize("stuck", ["first", "second", "both"])
def test_a_rebuild_that_cannot_clean_up_stops_instead_of_refusing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, stuck: str
) -> None:
    monkeypatch.setattr(resolve_pending, "ROOT", tmp_path)
    lines, first_run, second_run = _two_restated_runs()
    left = {
        "first": {first_run},
        "second": {second_run},
        "both": {first_run, second_run},
    }[stuck]
    # Custody text can name another run and span lines.
    _refuse_custody_of(
        monkeypatch, second_run, f"missing manifest:\n{second_run}/manifest.json"
    )
    _stuck_rmtree(monkeypatch, *left)
    with pytest.raises(resolve_pending.RestoreCleanupError) as raised:
        resolve_pending.restore_restatement_runs(
            lines, ledger_repo="o/r", ledger_branch="b"
        )
    # Not a refusal, which the daily path would report and publish past.
    assert not isinstance(
        raised.value, (resolve_pending.ledger_units.LedgerUnitError, CustodyError)
    )
    assert isinstance(raised.value.__cause__, CustodyError)
    # One line, naming the runs it left and no other: the alert reads the
    # traceback's last line.
    message = str(raised.value)
    assert "\n" not in message
    named = {
        run
        for run in (first_run, second_run)
        if run.relative_to(tmp_path).as_posix() in message
    }
    assert named == left
    assert {run for run in (first_run, second_run) if run.exists()} == left


def test_a_rollback_keeps_a_run_another_writer_made(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setattr(resolve_pending, "ROOT", tmp_path)
    lines, first_run, second_run = _two_restated_runs()
    reference = resolve_pending.response_archive_reference
    theirs = second_run / "manifest.json"

    def then_another_writer(run_dir: pathlib.Path, **kwargs: object) -> object:
        made = reference(run_dir, **kwargs)
        if run_dir == second_run:
            # After the rebuild found this run missing, before it writes.
            theirs.parent.mkdir(parents=True)
            theirs.write_text("{}")
        return made

    monkeypatch.setattr(
        resolve_pending, "response_archive_reference", then_another_writer
    )
    with pytest.raises(FileExistsError):
        resolve_pending.restore_restatement_runs(
            lines, ledger_repo="o/r", ledger_branch="b"
        )
    assert not first_run.exists()
    assert {path for path in tmp_path.rglob("*") if path.is_file()} == {theirs}


def test_a_leftover_the_file_system_cannot_report_on_stops_the_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setattr(resolve_pending, "ROOT", tmp_path)
    lines, first_run, second_run = _two_restated_runs()
    _refuse_custody_of(monkeypatch, second_run, "refused")
    rmtree, stat, lstat = shutil.rmtree, os.stat, os.lstat

    def failing_on_first_run(real: Any) -> Any:
        def call(path: Any, *args: object, **kwargs: object) -> Any:
            if isinstance(path, (str, os.PathLike)) and os.fspath(path) == str(
                first_run
            ):
                raise OSError(errno.EIO, "Input/output error", os.fspath(path))
            return real(path, *args, **kwargs)

        return call

    def leave_it_unreadable(path: object, *args: object, **kwargs: object) -> None:
        if pathlib.Path(str(path)) == first_run:
            # It stays, and from here the file system can't report on it. From
            # Python 3.14, Path.exists() reads that as absent.
            monkeypatch.setattr(os, "stat", failing_on_first_run(stat))
            monkeypatch.setattr(os, "lstat", failing_on_first_run(lstat))
            return None
        return rmtree(path, *args, **kwargs)

    monkeypatch.setattr(resolve_pending.shutil, "rmtree", leave_it_unreadable)
    with pytest.raises(resolve_pending.RestoreCleanupError) as raised:
        resolve_pending.restore_restatement_runs(
            lines, ledger_repo="o/r", ledger_branch="b"
        )
    assert isinstance(raised.value.__cause__, CustodyError)
    assert first_run.relative_to(tmp_path).as_posix() in str(raised.value)
    assert second_run.relative_to(tmp_path).as_posix() not in str(raised.value)


def test_a_daily_run_whose_rebuild_cannot_clean_up_stops(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: pathlib.Path,
) -> None:
    monkeypatch.setattr(resolve_pending, "ROOT", tmp_path)
    # The ledger exactly as the passing daily tests hold it, so the rebuild
    # gets past its checks and writes the restatement run.
    ledger = _restated_june_ledger()
    restated = json.loads(ledger.splitlines()[1])
    run_dir = resolve_pending.resolution_run_dir(restated["retrievedAt"])
    finalize = resolve_pending.finalize_resolution_manifest
    finalized: list[pathlib.Path] = []

    def refuse_the_restatement(path: pathlib.Path, manifest: dict) -> dict:
        finalized.append(path)
        if path == run_dir:
            raise CustodyError("refused")
        return finalize(path, manifest)

    monkeypatch.setattr(
        resolve_pending, "finalize_resolution_manifest", refuse_the_restatement
    )
    _stuck_rmtree(monkeypatch, run_dir)
    with pytest.raises(resolve_pending.RestoreCleanupError) as raised:
        _append_through_main(
            monkeypatch,
            capsys,
            tmp_path,
            ledger,
            exit_code=resolve_pending.EXIT_REFUSED_ROWS,
        )
    assert isinstance(raised.value.__cause__, CustodyError)
    # The rebuild reached the custody check of its own run and nothing after:
    # the daily run's own run was never finalized.
    assert finalized == [run_dir]
    # It stops before the refusal line the workflow publishes past. The
    # workflow reads stdout and stderr together.
    captured = capsys.readouterr()
    printed = captured.out + captured.err
    assert resolve_pending.RESTORE_REFUSED not in printed
    assert not any(line.startswith("restored") for line in printed.splitlines())
    assert run_dir.exists()


def test_a_dry_run_refuses_an_archive_a_rebuild_would_refuse(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    monkeypatch.setattr(resolve_pending, "ROOT", tmp_path)
    june, restated = _restated_june_rows()
    restated["responseArchive"]["gzipBytes"] += 1
    with pytest.raises(
        resolve_pending.ledger_units.LedgerUnitError, match="the rebuilt archive of"
    ):
        resolve_pending.restore_restatement_runs(
            [json.dumps(june), json.dumps(restated)],
            ledger_repo="o/r",
            ledger_branch="b",
            write=False,
        )
    assert list(tmp_path.iterdir()) == []


def test_a_restore_fault_prints_a_surrogate_it_quotes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    refusals: list[str] = []
    resolve_pending._refuse_restore(
        resolve_pending.ledger_units.LedgerUnitError(f"bad {chr(0xD800)} id"), refusals
    )
    assert refusals == ["bad \\ud800 id"]
    assert capsys.readouterr().out == (
        f"{resolve_pending.RESTORE_REFUSED} bad \\ud800 id\n"
    )


def test_a_daily_run_reads_a_ledger_row_holding_a_line_separator(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: pathlib.Path,
) -> None:
    # JSON lets a string hold a raw U+2028, where str.splitlines would cut it.
    other = _chronicle_june_row()
    other["source_record_id"] = "bls.other.first_print"
    other["measure"] = {"concept": "bls.other", "unit": "percent"}
    other["source"]["method_notes"] = "before\u2028after"
    ledger = _restated_june_ledger() + json.dumps(other, ensure_ascii=False) + "\n"
    row, _ = _append_through_main(monkeypatch, capsys, tmp_path, ledger)
    assert row["measure"]["unit"] == "count"


def test_catalog_curation_reads_a_ledger_row_holding_a_line_separator() -> None:
    # Curation reads the ledger through _jsonl_objects. Cut at the U+2028, the
    # row would be dropped as two unparsable halves, and a strip review would
    # decide on fewer rows than Chronicle holds.
    other = {"source_record_id": "b", "source": {"method_notes": "x\u2028y"}}
    payload = (
        json.dumps({"source_record_id": "a"})
        + "\n"
        + json.dumps(other, ensure_ascii=False)
        + "\n"
    ).encode("utf-8")
    assert resolve_pending._jsonl_objects(payload) == [{"source_record_id": "a"}, other]


def test_the_run_directory_guard_admits_what_utc_now_stamps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stamp = resolve_pending.utc_now()
    assert resolve_pending._RUN_STAMP.fullmatch(stamp), stamp
    monkeypatch.setattr(resolve_pending, "ROOT", pathlib.Path("/repo"))
    run_dir = resolve_pending.resolution_run_dir(stamp)
    assert run_dir.parent == pathlib.Path("/repo/records/resolutions") / stamp[:10]


def test_the_guard_matches_the_concept_under_another_record_id() -> None:
    # Chronicle keys identity on the measure concept, not the record id. A
    # row filed under another id whose concept is the series plus its own
    # month is the same lineage.
    quits = "bls.jolts.quits_rate"
    spec = resolve_pending.BLS_API_ADAPTERS[quits]
    row = copy.deepcopy(_chronicle_june_row())
    row["source_record_id"] = "legacy.quits.june_2026.first_print"
    row["measure"]["unit"] = "rate"
    for token in ("2026_06", "2026-06", "june_2026", "jun_2026"):
        row["measure"]["concept"] = f"{quits}.{token}"
        assert resolve_pending.bls_ledger_unit_conflict([row], quits, spec), token
    row["measure"]["concept"] = quits
    assert resolve_pending.bls_ledger_unit_conflict([row], quits, spec)
    # A suffix that is not this row's own month names another concept.
    for token in ("total", "2026_07", "july_2026", "2026"):
        row["measure"]["concept"] = f"{quits}.{token}"
        assert resolve_pending.bls_ledger_unit_conflict([row], quits, spec) is None


def test_every_registrable_spec_names_its_own_series() -> None:
    for stem in REGISTRABLE:
        spec = resolve_pending.BLS_API_ADAPTERS[stem]
        assert spec["series_stem"] == stem


def test_the_guard_ignores_other_identities_and_other_series() -> None:
    june = _chronicle_june_row()
    spec = resolve_pending.BLS_API_ADAPTERS[PRODUCTION]
    # Chronicle keys identity on entity and geography too.
    other_entity = copy.deepcopy(june)
    other_entity["entity"] = {"name": "person", "role": "employed"}
    assert (
        resolve_pending.bls_ledger_unit_conflict([other_entity], PRODUCTION, spec)
        is None
    )
    other_place = copy.deepcopy(june)
    other_place["geography"] = dict(other_place["geography"], id="CA")
    assert (
        resolve_pending.bls_ledger_unit_conflict([other_place], PRODUCTION, spec)
        is None
    )
    # A neighbouring stem that shares a prefix is another series.
    transport = "bls.cps.employed_people_by_occupation.transportation_material_moving"
    assert (
        resolve_pending.bls_ledger_unit_conflict(
            [june], transport, resolve_pending.BLS_API_ADAPTERS[transport]
        )
        is None
    )
    # A series whose lineage already holds the unit it emits is untouched.
    openings = copy.deepcopy(june)
    openings["source_record_id"] = "bls.jolts.job_openings.june_2026.first_print"
    openings["measure"]["concept"] = "bls.jolts.job_openings.june_2026"
    openings["measure"]["unit"] = "count"
    assert (
        resolve_pending.bls_ledger_unit_conflict(
            [openings],
            "bls.jolts.job_openings",
            resolve_pending.BLS_API_ADAPTERS["bls.jolts.job_openings"],
        )
        is None
    )


def _dry_run_an_august_a19_print(
    monkeypatch: pytest.MonkeyPatch, ledger: str
) -> tuple[str, list[str]]:
    """Set up the real-router run above against ``ledger``.

    Returns the reference, and the list the run's BLS fetches land in. Each
    fetch raises, so a caller's run must stop before it.
    """

    series = PRODUCTION
    contract = register_targets.build_contract(
        _target(series, period="2026-08", release="2026-09-04"), dt.date(2026, 8, 13)
    )
    ref = contract["dataPointId"]
    fetched: list[str] = []

    def fetch(series_id: str, start: int, end: int):
        fetched.append(series_id)
        raise AssertionError("the run must stop before the keyless request")

    log = {
        "entries": [
            {
                "kind": "prediction_recorded",
                "forecastSlug": "slug",
                "resolutionDate": "2026-09-04",
                "unit": "millions",
            }
        ],
        "resolutionLinks": [
            {"status": "pending", "targetFactRef": ref, "forecastSlug": "slug"}
        ],
    }
    monkeypatch.setattr(resolve_pending, "load_thesis_log", lambda _url: log)
    monkeypatch.setattr(
        resolve_pending, "ledger_state", lambda *_args: (ledger, "blob", "b" * 40)
    )
    monkeypatch.setattr(
        resolve_pending,
        "registration_contracts",
        lambda: {ref: {"targetContentHash": "a" * 64, "contract": contract}},
    )
    monkeypatch.setattr(resolve_pending, "utc_now", lambda: "2026-09-25T13:40:00Z")
    monkeypatch.setattr(resolve_pending, "bls_series_rows", fetch)
    monkeypatch.setattr(sys, "argv", ["resolve_pending.py", "--dry-run"])
    return ref, fetched


def test_resolver_refuses_a_capture_before_spending_a_request(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A June row in another plain unit: the reference is refused, nothing is
    # fetched, nothing is proposed, and the run exits EXIT_REFUSED_ROWS.
    june = copy.deepcopy(_chronicle_june_row())
    june["measure"]["unit"] = "rate"
    ref, fetched = _dry_run_an_august_a19_print(monkeypatch, json.dumps(june) + "\n")
    # A clean run that refused rows: the workflow publishes what was appended
    # and then fails the job, so the alarm fires.
    assert resolve_pending.main() == resolve_pending.EXIT_REFUSED_ROWS == 3
    out = capsys.readouterr().out
    assert f"LEDGER UNIT CONFLICT (refusing): {ref}" in out
    assert "nothing new to record" in out
    assert "1 reference(s) refused for a Chronicle unit conflict" in out
    assert fetched == []


def test_a_scaled_row_of_any_series_stops_the_run_before_a_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    june = _chronicle_june_row()
    other = {
        **june,
        "source_record_id": "bls.other_series.2026_06.first_print",
        "measure": {**june["measure"], "concept": "bls.other_series.2026_06"},
    }
    for row in (june, other):
        _, fetched = _dry_run_an_august_a19_print(monkeypatch, json.dumps(row) + "\n")
        with pytest.raises(
            resolve_pending.ledger_units.LedgerUnitError,
            match="1 current ledger row",
        ):
            resolve_pending.main()
        assert fetched == []


# --- invariants, checked exhaustively over their whole realistic domain -------


def test_invariant_every_thousands_level_scales_to_exact_millions() -> None:
    # For every integer level up to 30 million people (A-19's largest row is
    # about 16 million), the emitted value is exactly thousands / 1000 at
    # three decimals: no float noise, no lost or invented digit.
    spec = resolve_pending.BLS_API_ADAPTERS[PRODUCTION]
    for thousands in range(0, 30_001):
        rows = {"2030-01": {"value": float(thousands), "latest": True}}
        value, refusal = resolve_pending.bls_transformed_value(rows, spec, "2030-01")
        assert refusal is None
        assert Decimal(repr(value)) == Decimal(thousands) / 1000, thousands


def test_invariant_only_a_bls_api_binding_leaves_the_archive_leg() -> None:
    # For every adapter the registrar offers, and for no registration at all,
    # an A-19 reference routes to the BLS API leg exactly when it binds
    # bls-api, and to the a19 leg otherwise.
    for series in A19_SERIES:
        contract = _contract(series)
        ref = contract["dataPointId"]
        assert _route(ref, None) == ["a19"]
        for adapter in sorted(register_targets.SOURCE_ADAPTERS):
            candidate = copy.deepcopy(contract)
            candidate["sourceBinding"]["adapter"] = adapter
            expected = (
                ["bls_api"]
                if adapter == resolve_pending.BLS_API_BINDING_ADAPTER
                else ["a19"]
            )
            assert _route(ref, {"contract": candidate}) == expected, (ref, adapter)
            if adapter != resolve_pending.BLS_API_BINDING_ADAPTER:
                assert _refusal(candidate) is not None, (ref, adapter)


def test_invariant_the_guard_does_not_depend_on_row_order() -> None:
    # Over every ordering of a ledger with a versioned thousands row, its
    # correction in count, an unrelated July row and a legacy thousands row,
    # the verdict is the same: Chronicle's current view is a set.
    june = _chronicle_june_row()
    spec = resolve_pending.BLS_API_ADAPTERS[PRODUCTION]
    v1 = _versioned(june, "v1")
    correction = _versioned(june, "v2", supersedes="v1")
    correction["measure"]["unit"] = "count"
    july = copy.deepcopy(correction)
    july["assertionVersion"] = {"id": "v3"}
    july["source_record_id"] = f"{PRODUCTION}.2026_07.first_print"
    july["period"] = {"type": "month", "value": "2026-07"}
    july["measure"]["concept"] = f"{PRODUCTION}.2026_07"
    for rows, expected in (
        ([v1, correction, july], None),
        ([v1, correction, july, june], "thousands"),
    ):
        for order in itertools.permutations(rows):
            refusal = resolve_pending.bls_ledger_unit_conflict(
                list(order), PRODUCTION, spec
            )
            if expected is None:
                assert refusal is None, order
            else:
                assert refusal is not None and expected in refusal, order


def test_every_registrable_lineage_already_holds_the_unit_it_stores() -> None:
    # The guard runs for every registrable series. In Chronicle's frozen
    # catalog each one's economy/aggregate lineage in the United States is
    # either a placeholder or already in the unit the resolver stores for its
    # spec, so the guard refuses none of them.
    catalog = json.loads(
        (ROOT / "tests" / "fixtures" / "ledger_series_catalog.json").read_text()
    )["series"]
    for stem in REGISTRABLE:
        spec = resolve_pending.BLS_API_ADAPTERS[stem]
        units = {
            row["unit"]
            for row in catalog
            if row["concept"] == stem
            and (row.get("entity") or {})
            in ({}, {"name": "economy", "role": "aggregate"})
            and (row.get("geography") or {}).get("id") == "0100000US"
            and row["unit"] is not None
        }
        stored = resolve_pending.ledger_units.base_unit(spec["unit"]) or spec["unit"]
        assert units <= {stored}, (stem, units)
