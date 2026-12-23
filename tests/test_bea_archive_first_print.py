"""BEA Data Archive leg: a missed release day read from BEA's own archive copy.

Invariants these tests hold the leg to:

- The archive leg runs only after a registered release day, only for the two
  NIPA Table 5.3.5 stems, and never for the ITA stem.
- Every value it returns is the registered row's newest column in millions
  times 0.001, rounded to four places, and it is the same number the live
  iTable leg read from the same release (the differential test below).
- It resolves only when BEA's index lists exactly one Advance folder, named
  for the registered day, with no estimate dated earlier; when the workbook
  states that day as its publication day; and when BEA's server dates the
  workbook's last modification to that UTC day. Anything else refuses, except
  a transport failure or a quarter the index does not list yet, which defer.
- No input bytes raise: every malformed index or workbook is a refusal.
- A run's append gate accepts both cells. The ledger stores exactly the
  printed dollars in base units, with the pair the leg read.
"""

from __future__ import annotations

import base64
import datetime as dt
import email.utils
import hashlib
import http.client
import http.server
import io
import json
import pathlib
import re
import socket
import string
import sys
import threading
import urllib.error
import urllib.request
import urllib.response
import warnings
import zipfile
from collections.abc import Callable
from decimal import Decimal
from typing import Any
from xml.sax.saxutils import escape

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import ledger_units  # noqa: E402
import register_targets  # noqa: E402
import resolution_status  # noqa: E402
import resolve_pending  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "bea_archive"
ITABLE_FIXTURES = ROOT / "tests" / "fixtures" / "ingestion_wave1" / "bea"
RELEASE_DAY = dt.date(2026, 7, 30)
Q3_RELEASE_DAY = dt.date(2026, 10, 29)
PERIOD = "2026-04"
NONRES = "bea.private_nonresidential_fixed_investment"
RD = "bea.research_and_development_fixed_investment"
ITA = "bea.ita.personal_transfer_payments"
WORKBOOK = (FIXTURES / "section5-2026-q2-advance.xlsx").read_bytes()
INDEX = (FIXTURES / "index-2026-q2.json").read_bytes()
WORKBOOK_URL = (
    "https://apps.bea.gov/histdata/Files/Releases/GDP_and_PI/2026/Q2/"
    "Advance_July-30-2026/Section5all_xls.xlsx"
)
INDEX_URL = (
    "https://apps.bea.gov/histdata/core/data/Fea_DisplayChildrenC/"
    "?HistMainId=7&thePath=%2FInetpub%2Fwwwroot%2Fwebsite%2Fwebsite%2FHistData"
    "%2FFiles%2FReleases%2FGDP_and_PI%5C2026%5CQ2&getFiles=false&getDirs=true"
)
WORKBOOK_HEADERS = {
    "content-type": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    ),
    "content-length": "1807316",
    "last-modified": "Thu, 30 Jul 2026 13:48:02 GMT",
    "etag": '"73a973a2a20dd1:0"',
}
INDEX_HEADERS = {"content-type": "application/json", "content-length": "2469"}
QUARTER_ROOT = resolve_pending.BEA_ARCHIVE_SERVER_ROOT + "\\2026\\Q2\\"
MISSED = "FIRST-PRINT WINDOW MISSED (refusing)"


def _spec(series: str) -> dict[str, Any]:
    return resolve_pending.BEA_RELEASE_ADAPTERS[series]


def _archive_spec(series: str) -> dict[str, str]:
    return resolve_pending.BEA_ARCHIVE_ADAPTERS[series]


# --- the fixtures -----------------------------------------------------------


def test_archive_fixtures_are_hash_pinned() -> None:
    assert len(WORKBOOK) == 1_807_316
    assert hashlib.sha256(WORKBOOK).hexdigest() == (
        "5d0bc3fd1d1fe216418dc5dfe3c5737fbe240086dd5f3a2cd77d7ed6ceaf8439"
    )
    assert len(INDEX) == 2_469
    assert hashlib.sha256(INDEX).hexdigest() == (
        "dacf6b33932a14c73236f144451576f952207702a2e27c775686ae72eec93191"
    )


def test_archive_urls_are_the_ones_the_fixtures_came_from() -> None:
    assert resolve_pending.BEA_ARCHIVE_ALLOWED_HOSTS == ("apps.bea.gov",)
    assert resolve_pending.bea_archive_index_url(PERIOD) == INDEX_URL
    for series in (NONRES, RD):
        assert (
            resolve_pending.bea_archive_workbook_url(_spec(series), PERIOD, RELEASE_DAY)
            == WORKBOOK_URL
        )
    assert (
        resolve_pending.bea_archive_estimate_folder(dt.date(2026, 4, 9), "Third")
        == "Third_April-09-2026"
    )
    assert (
        resolve_pending.bea_archive_estimate_folder(dt.date(2026, 10, 29))
        == "Advance_October-29-2026"
    )
    with pytest.raises(ValueError, match="quarter start"):
        resolve_pending.bea_archive_index_url("2026-Q2")


def test_archive_adapters_cover_exactly_the_two_nipa_stems() -> None:
    assert set(resolve_pending.BEA_ARCHIVE_ADAPTERS) == {NONRES, RD}
    assert ITA in resolve_pending.BEA_RELEASE_ADAPTERS
    for series in resolve_pending.BEA_ARCHIVE_ADAPTERS:
        assert _spec(series)["table_id"] == "T50305"
        assert _spec(series).get("variant") is None


# --- the differential check against the live leg ------------------------------


@pytest.mark.parametrize(
    ("series", "value", "printed", "row"),
    [(NONRES, 4623.657, 4_623_657.0, 10), (RD, 937.772, 937_772.0, 26)],
)
def test_archive_workbook_reads_the_first_print_the_live_itable_served(
    series: str, value: float, printed: float, row: int
) -> None:
    reading, refusal = resolve_pending.bea_archive_reading(
        WORKBOOK, _spec(series), _archive_spec(series), PERIOD, RELEASE_DAY
    )
    assert refusal is None
    assert reading == {
        "value": value,
        "printedMillions": printed,
        "sheet": "T50305-Q",
        "row": row,
        "column": "2026Q2",
        "seriesCode": _archive_spec(series)["series_code"],
        "publishedLine": "Data published July 30, 2026",
    }
    # The live leg's own parse of the iTable response captured on 2026-08-07,
    # while the advance estimate was still BEA's current print.
    live_raw = (ITABLE_FIXTURES / "nipa-table-5-3-5-2026-q2.json").read_bytes()
    assert resolve_pending.bea_itable_value(
        live_raw, _spec(series), PERIOD, RELEASE_DAY
    ) == (reading["value"], None)


# --- the archive index --------------------------------------------------------


def _index(paths: Any, **overrides: Any) -> bytes:
    body = json.loads(INDEX)
    body["FileArray"] = paths
    body.update(overrides)
    return json.dumps(body).encode()


def _q2_paths() -> list[str]:
    return list(json.loads(INDEX)["FileArray"])


def test_index_check_accepts_the_q2_index() -> None:
    assert resolve_pending.bea_archive_index_check(INDEX, PERIOD, RELEASE_DAY) == (
        None,
        None,
    )


@pytest.mark.parametrize("paths", [[], None])
def test_index_check_defers_a_quarter_with_no_estimate_yet(paths: Any) -> None:
    assert resolve_pending.bea_archive_index_check(
        _index(paths), PERIOD, RELEASE_DAY
    ) == ("the archive index lists no estimate for 2026 Q2 yet", None)


@pytest.mark.parametrize(
    ("raw", "fragment"),
    [
        (b"<!DOCTYPE html><html></html>", "not UTF-8 JSON"),
        (b"\xff\xfe", "not UTF-8 JSON"),
        pytest.param(
            b'{"FileArray":'
            + json.dumps([QUARTER_ROOT + "Advance_July-29-2026"]).encode()
            + b","
            + INDEX[1:],
            "not UTF-8 JSON",
            id="duplicate-FileArray",
        ),
        pytest.param(
            b'{"extra":{"key":1,"key":2},' + INDEX[1:],
            "not UTF-8 JSON",
            id="nested-duplicate",
        ),
        *[
            pytest.param(
                b'{"unused":' + token.encode() + b"," + INDEX[1:],
                "not UTF-8 JSON",
                id=f"non-json-{token}",
            )
            for token in ("NaN", "Infinity", "-Infinity")
        ],
        (b"[]", "not a JSON object"),
        (_index(None, MainName="Regional"), "names 'Regional'"),
        (_index(None, FolderPattern="GDP\\x"), "folder pattern"),
        (_index("Advance_July-30-2026"), "folder list is malformed"),
        (_index([1]), "folder list is malformed"),
        (
            _index([resolve_pending.BEA_ARCHIVE_SERVER_ROOT + "\\2026\\Q3\\x"]),
            "outside 2026 Q2",
        ),
        (_index([QUARTER_ROOT + "Advance"]), "names no estimate and day"),
        (_index([QUARTER_ROOT + "Advance_Julember-30-2026"]), "no calendar day"),
        (_index([QUARTER_ROOT + "Advance_July-32-2026"]), "no calendar day"),
        (
            _index([QUARTER_ROOT + "Advance_July-30-2026\\UND"]),
            "unverified archive estimate parents",
        ),
        (
            _index([*_q2_paths(), QUARTER_ROOT + "Advance_July-29-2026\\UND"]),
            "unverified archive estimate parents",
        ),
        (
            _index([*_q2_paths(), QUARTER_ROOT + "Initial_July-29-2026\\UND"]),
            "unverified archive estimate parents",
        ),
        (
            _index([*_q2_paths(), QUARTER_ROOT + "Advance_July-31-2026"]),
            "not exactly the registered 'Advance_July-30-2026'",
        ),
        pytest.param(
            _index([*_q2_paths(), QUARTER_ROOT + "Advance_July-30-2026"]),
            "not exactly the registered 'Advance_July-30-2026'",
            id="duplicate-advance",
        ),
        (
            _index([QUARTER_ROOT + "Second_August-26-2026"]),
            "Advance folders [], not exactly",
        ),
        (
            _index([*_q2_paths(), QUARTER_ROOT + "Initial_July-15-2026"]),
            "estimates dated before the registered release day",
        ),
    ],
    ids=lambda value: "index" if isinstance(value, bytes) else None,
)
def test_index_check_refuses(raw: bytes, fragment: str) -> None:
    deferral, refusal = resolve_pending.bea_archive_index_check(
        raw, PERIOD, RELEASE_DAY
    )
    assert deferral is None
    assert refusal is not None and fragment in refusal


def test_index_check_refuses_deep_nesting_instead_of_recursing() -> None:
    assert resolve_pending.bea_archive_index_check(
        b"[" * 100_000, PERIOD, RELEASE_DAY
    ) == (None, "the archive index is not UTF-8 JSON")


def test_index_check_refuses_another_registered_day() -> None:
    _deferral, refusal = resolve_pending.bea_archive_index_check(
        INDEX, PERIOD, dt.date(2026, 7, 29)
    )
    assert refusal == (
        "the archive index lists Advance folders ['Advance_July-30-2026'], not "
        "exactly the registered 'Advance_July-29-2026'"
    )


@settings(max_examples=200, deadline=None)
@given(
    st.lists(
        st.dates(min_value=dt.date(2026, 1, 1), max_value=dt.date(2027, 12, 31)),
        max_size=4,
    )
)
def test_index_check_refuses_exactly_when_an_estimate_predates_the_day(
    days: list[dt.date],
) -> None:
    paths = [QUARTER_ROOT + "Advance_July-30-2026"] + [
        QUARTER_ROOT + resolve_pending.bea_archive_estimate_folder(day, "Second")
        for day in days
    ]
    deferral, refusal = resolve_pending.bea_archive_index_check(
        _index(paths), PERIOD, RELEASE_DAY
    )
    assert deferral is None
    assert (refusal is not None) == any(day < RELEASE_DAY for day in days)


# --- the posting gate -----------------------------------------------------------


@pytest.mark.parametrize(
    ("header", "refused"),
    [
        ("Thu, 30 Jul 2026 13:48:02 GMT", False),
        ("Thu, 30 Jul 2026 00:00:00 GMT", False),
        ("Thu, 30 Jul 2026 23:59:59 GMT", False),
        ("Fri, 31 Jul 2026 00:00:00 GMT", True),
        ("Wed, 29 Jul 2026 23:59:59 GMT", True),
        ("Wed, 26 Aug 2026 13:30:00 GMT", True),
        (None, True),
        ("", True),
        ("not a date", True),
    ],
)
def test_posting_gate(header: str | None, refused: bool) -> None:
    refusal = resolve_pending.bea_archive_posting_refusal(header, RELEASE_DAY)
    assert (refusal is not None) == refused


@pytest.mark.parametrize(
    ("day", "header"),
    [
        (Q3_RELEASE_DAY, "Thu, 29 Oct 2026 22:30:00 -04:00"),
        (Q3_RELEASE_DAY, "Thu, 29 Oct 2026 22:30:00 XYZ"),
        (Q3_RELEASE_DAY, "Thu, 29 Oct 2026 22:30:00"),
        (Q3_RELEASE_DAY, "Fri, 31 Dec 9999 23:59:59 -0100"),
        (Q3_RELEASE_DAY, "Thu, 29 Oct 2026 22:30:00 GMT -0400"),
        (Q3_RELEASE_DAY, "Thu, 29 Oct 2026 22:30:00 -04"),
        (RELEASE_DAY, "Thu, 30 Jul 2026 22:00:00 -0400"),
        (RELEASE_DAY, "Thu, 30 Jul 2026 13:48:02 +0000"),
        (RELEASE_DAY, "Thu, 30 Jul 2026 13:48:02 GMT , Fri, 31 Jul 2026 13:48:02 GMT"),
        pytest.param(RELEASE_DAY, "Thu, 30 Jul 0026 13:48:02 GMT", id="small-year"),
        (RELEASE_DAY, "Fri, 30 Jul 2026 13:48:02 GMT"),
        (RELEASE_DAY, "Thu, ３0 Jul 2026 13:48:02 GMT"),
        (RELEASE_DAY, "Thu, 30 Jul 2026 13:48:02 GMT "),
    ],
)
def test_unreadable_posting_date_refuses(day: dt.date, header: str) -> None:
    refusal = resolve_pending.bea_archive_posting_refusal(header, day)
    assert refusal is not None and "unreadable" in refusal


@settings(max_examples=300, deadline=None)
@given(
    st.datetimes(
        min_value=dt.datetime(2026, 7, 28),
        max_value=dt.datetime(2026, 8, 2),
        timezones=st.just(dt.timezone.utc),
    )
)
def test_posting_gate_passes_exactly_the_release_days_utc_instants(
    moment: dt.datetime,
) -> None:
    header = email.utils.format_datetime(moment.replace(microsecond=0), usegmt=True)
    refusal = resolve_pending.bea_archive_posting_refusal(header, RELEASE_DAY)
    assert (refusal is None) == (moment.date() == RELEASE_DAY)


# --- the workbook reader ------------------------------------------------------


def _cell(reference: str, value: Any, *, formula: bool = False) -> str:
    if isinstance(value, tuple):
        cell_type, text = value
        return f'<c r="{reference}" t="{cell_type}"><v>{escape(text)}</v></c>'
    if isinstance(value, str):
        return (
            f'<c r="{reference}" t="inlineStr"><is><t xml:space="preserve">'
            f"{escape(value)}</t></is></c>"
        )
    body = "<f>1+1</f>" if formula else ""
    return f'<c r="{reference}">{body}<v>{value!r}</v></c>'


def _sheet_xml(cells: dict[str, Any], formulas: frozenset[str]) -> str:
    rows: dict[int, list[str]] = {}
    for reference, value in cells.items():
        row = int(re.sub(r"[A-Z]+", "", reference))
        rows.setdefault(row, []).append(
            _cell(reference, value, formula=reference in formulas)
        )
    body = "".join(
        f'<row r="{row}">{"".join(items)}</row>' for row, items in sorted(rows.items())
    )
    return (
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"<sheetData>{body}</sheetData></worksheet>"
    )


def _table(**changes: Any) -> dict[str, Any]:
    """The layout of BEA's Table 5.3.5 sheet, cut to two quarters."""

    cells: dict[str, Any] = {
        "A1": "Table 5.3.5. Private Fixed Investment by Type",
        "A2": "[Millions of dollars] Seasonally adjusted at annual rates",
        "A3": "Quarterly data from 2026Q1 to 2026Q2",
        "A4": "Bureau of Economic Analysis",
        "A5": "Data published July 30, 2026",
        "A6": "File created Jul 29 2026 11:34AM",
        "A8": "Line",
        "D8": "2026Q1",
        "E8": "2026Q2",
        "A9": "1",
        "B9": "    Private fixed investment",
        "C9": "A007RC",
        "D9": 5662069.0,
        "E9": 5809422.0,
        "A10": "2",
        "B10": "Nonresidential",
        "C10": "A008RC",
        "D10": 4490516.0,
        "E10": 4623657.0,
        "A26": "18",
        "B26": "    Research and development\\6\\",
        "C26": "Y006RC",
        "D26": 920000.0,
        "E26": 937772.0,
        "A42": "1. Includes petroleum and mineral exploration.",
    }
    for reference, value in changes.items():
        if value is None:
            cells.pop(reference, None)
        else:
            cells[reference] = value
    return cells


def _workbook(
    cells: dict[str, Any] | None = None,
    *,
    sheet_name: str = "T50305-Q",
    sheet_xml: str | None = None,
    formulas: frozenset[str] = frozenset(),
    target: str = "worksheets/sheet1.xml",
    target_mode: str | None = None,
    extra: dict[str, str] | None = None,
    encrypted: bool = False,
) -> bytes:
    buffer = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # duplicate member names, on purpose
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("[Content_Types].xml", "<Types/>")
            archive.writestr(
                "xl/workbook.xml",
                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml'
                '/2006/main" xmlns:r="http://schemas.openxmlformats.org/'
                'officeDocument/2006/relationships"><sheets><sheet name="'
                f'{sheet_name}" sheetId="1" r:id="rId1"/></sheets></workbook>',
            )
            mode = f' TargetMode="{target_mode}"' if target_mode else ""
            archive.writestr(
                "xl/_rels/workbook.xml.rels",
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/'
                '2006/relationships"><Relationship Id="rId1" Type="worksheet" '
                f'Target="{target}"{mode}/></Relationships>',
            )
            archive.writestr(
                "xl/worksheets/sheet1.xml",
                sheet_xml or _sheet_xml(_table() if cells is None else cells, formulas),
            )
            for name, data in (extra or {}).items():
                archive.writestr(name, data)
    raw = buffer.getvalue()
    return _flag_encrypted(raw, "xl/worksheets/sheet1.xml") if encrypted else raw


def _flag_encrypted(raw: bytes, name: str) -> bytes:
    """Set the encryption bit on one member's central-directory entry.

    zipfile clears flag bits when it writes, so the bit is set afterwards, in
    the directory a reader lists members from.
    """

    data = bytearray(raw)
    start = 0
    while (at := data.find(b"PK\x01\x02", start)) >= 0:
        name_length = int.from_bytes(data[at + 28 : at + 30], "little")
        if bytes(data[at + 46 : at + 46 + name_length]) == name.encode():
            flags = int.from_bytes(data[at + 8 : at + 10], "little") | 0x1
            data[at + 8 : at + 10] = flags.to_bytes(2, "little")
            return bytes(data)
        start = at + 4
    raise AssertionError(f"no central-directory entry for {name}")


def _read(raw: bytes, series: str = NONRES) -> tuple[dict[str, Any] | None, str | None]:
    return resolve_pending.bea_archive_reading(
        raw, _spec(series), _archive_spec(series), PERIOD, RELEASE_DAY
    )


def test_synthetic_layout_reads_like_the_official_workbook() -> None:
    for series in (NONRES, RD):
        synthetic, synthetic_refusal = _read(_workbook(), series)
        official, official_refusal = _read(WORKBOOK, series)
        assert synthetic_refusal is None and official_refusal is None
        assert synthetic is not None and official is not None
        assert synthetic["value"] == official["value"]
        assert synthetic["publishedLine"] == official["publishedLine"]


@pytest.mark.parametrize("identifier", [("n", "2.00"), "  2  "])
def test_workbook_reader_matches_exact_numeric_and_normalized_text_lines(
    identifier: Any,
) -> None:
    assert _read(_workbook(_table(A10=identifier))) == _read(_workbook())


@pytest.mark.parametrize(
    ("raw", "fragment"),
    [
        (b"", "did not open"),
        (b"<!DOCTYPE html><html><title>BEA</title></html>", "did not open"),
        (_workbook(_table(A1="Table 5.3.6. Real Private Fixed Investment")), "title"),
        (
            _workbook(
                _table(A2="[Billions of dollars] Seasonally adjusted at annual rates")
            ),
            "unit",
        ),
        (
            _workbook(
                _table(
                    A2="[Millions of dollars] Not Seasonally adjusted at annual rates"
                )
            ),
            "unit",
        ),
        pytest.param(
            _workbook(_table(A2=_table()["A2"] + ", except line 2, in billions")),
            "unit",
            id="unit-exception",
        ),
        (_workbook(_table(A3="Quarterly data from 2026Q1 to 2026Q1")), "span"),
        (_workbook(_table(A3=None)), "span"),
        (_workbook(_table(A5="Data published July 29, 2026")), "July 29"),
        (_workbook(_table(A5="Data published August 26, 2026")), "release day"),
        (_workbook(_table(A5="Data published Julember 30, 2026")), "release day"),
        (_workbook(_table(A5=None)), "release day"),
        (_workbook(_table(A20="Line")), "header row, found 2"),
        (_workbook(_table(A8="Lines")), "header row, found 0"),
        (_workbook(_table(E8="2026Q3")), "2026Q2 archive column, found 0"),
        (_workbook(_table(D8="2026Q2")), "2026Q2 archive column, found 2"),
        (_workbook(_table(D8="2026Q3")), "not the table's newest"),
        (_workbook(_table(F8="2026Q3")), "not the table's newest"),
        pytest.param(
            _workbook(_table(F8="2025Q4")),
            "not the table's newest",
            id="older-trailing-quarter",
        ),
        (_workbook(_table(A11="2")), "line 2 row, found 2"),
        (_workbook(_table(A10=None)), "line 2 row, found 0"),
        (
            _workbook(_table(A10=("n", "2.0000000000000001"))),
            "line 2 row, found 0",
        ),
        (_workbook(_table(B10="Residential")), "is 'Residential'"),
        (_workbook(_table(B10="Nonresidential structures")), "is 'Nonresidential st"),
        (_workbook(_table(C10="A009RC")), "series code 'A009RC'"),
        (_workbook(_table(C10="A008RCX")), "series code 'A008RCX'"),
        (_workbook(_table(E10=".....")), "not numeric"),
        (_workbook(_table(E10=-1.0)), "nonnegative finite"),
        (_workbook(_table(E10=("n", "1e309"))), "nonnegative finite"),
        (_workbook(_table(E10=4623657.25)), "4623657.25 million"),
        (
            _workbook(_table(E10=("n", "4623657.00000000001"))),
            "4623657.00000000001 million",
        ),
        *[
            pytest.param(
                _workbook(_table(E10=("n", text))),
                "invalid numeric cell at 'E10'",
                id=f"invalid-number-{text!r}",
            )
            for text in (
                "4__623657",
                "_4623657",
                "4.623657e_6",
                "NaN",
                "inf",
                "Infinity",
                "４623657",
                " 4623657",
                "4623657 ",
                "+4623657",
                "4623657.",
                ".5",
                "",
            )
        ],
        (_workbook(_table(E10=("d", "2026-07-30"))), "unknown type 'd'"),
        (_workbook(formulas=frozenset({"E10"})), "formula cell 'E10'"),
        (_workbook(sheet_name="T50305-A"), "one 'T50305-Q' sheet"),
        (_workbook(target_mode="External"), "points outside the workbook"),
        (_workbook(target="../../evil.xml"), "points outside xl/"),
        (_workbook(target="worksheets/missing.xml"), "missing"),
        (_workbook(extra={"../evil.xml": "x"}), "unsafe member path"),
        (_workbook(extra={"/evil.xml": "x"}), "unsafe member path"),
        (_workbook(extra={"xl\\evil.xml": "x"}), "unsafe member path"),
        (_workbook(extra={"xl/workbook.xml": "<x/>"}), "duplicate ZIP members"),
        (_workbook(encrypted=True), "encrypted ZIP members"),
        (_workbook(_table(A10001="x")), "exceeds the adapter's size"),
        # Column BXY is the 2,001st: one past the reader's limit.
        (_workbook(_table(BXY10=1.0)), "exceeds the adapter's size"),
    ],
    # ZIP timestamps can differ across workers collecting these mutations.
    ids=lambda value: "workbook" if isinstance(value, bytes) else None,
)
def test_workbook_reader_refuses(raw: bytes, fragment: str) -> None:
    reading, refusal = _read(raw)
    assert reading is None
    assert refusal is not None and fragment in refusal


@pytest.mark.parametrize(
    ("reference", "series", "replacement"),
    [
        ("E10", NONRES, None),
        ("E10", NONRES, "4623657"),
        ("E10", NONRES, ("b", "1")),
        ("E26", RD, None),
        ("E26", RD, "937772"),
        ("E26", RD, ("b", "1")),
    ],
)
def test_target_requires_a_numeric_cell(
    reference: str, series: str, replacement: Any
) -> None:
    reading, refusal = _read(_workbook(_table(**{reference: replacement})), series)
    assert reading is None and refusal and "not numeric" in refusal


def _shared_publication(index: int | str, line: str) -> bytes:
    return _workbook(
        _table(A5=("s", str(index))),
        extra={"xl/sharedStrings.xml": f"<sst><si><t>{escape(line)}</t></si></sst>"},
    )


@pytest.mark.parametrize("index", [-1, 1, "0_0", " 0", "0 ", "+0", "٠", ""])
def test_workbook_reader_refuses_invalid_shared_string_index(index: int | str) -> None:
    # Python's -1 would supply the correct date from the end of the list, and
    # int() reads every spelling of 0 here as the one valid index.
    reading, refusal = _read(_shared_publication(index, _table()["A5"]))
    assert reading is None and refusal == "invalid shared-string index at 'A5'"


def test_workbook_reader_refuses_duplicate_cell_references() -> None:
    sheet = _sheet_xml(_table(), frozenset()).replace(
        "</sheetData>", '<row r="99"><c r="E10"><v>1</v></c></row></sheetData>'
    )
    reading, refusal = _read(_workbook(sheet_xml=sheet))
    assert reading is None and refusal == "duplicate cell reference 'E10'"


def test_workbook_reader_refuses_multiple_values_in_one_cell() -> None:
    sheet = _sheet_xml(_table(), frozenset()).replace(
        "<v>4623657.0</v>", "<v>4623657.0</v><v>4789123.0</v>"
    )
    assert _read(_workbook(sheet_xml=sheet)) == (None, "multiple values at 'E10'")


@pytest.mark.parametrize("markup", ["4623657<v>4789123</v>", "4623657.0<x/>1"])
def test_workbook_reader_refuses_markup_in_value(markup: str) -> None:
    sheet = _sheet_xml(_table(), frozenset()).replace(
        "<v>4623657.0</v>", f"<v>{markup}</v>"
    )
    assert _read(_workbook(sheet_xml=sheet)) == (None, "non-scalar value at 'E10'")


def test_workbook_reader_refuses_markup_in_shared_string_index() -> None:
    sheet = _sheet_xml(_table(A5=("s", "0")), frozenset()).replace(
        "<v>0</v>", "<v>0<x/>1</v>"
    )
    strings = f"<sst><si><t>{_table()['A5']}</t></si></sst>"
    raw = _workbook(sheet_xml=sheet, extra={"xl/sharedStrings.xml": strings})
    assert _read(raw) == (None, "non-scalar value at 'A5'")


def test_workbook_reader_refuses_oversized_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert resolve_pending.BEA_ARCHIVE_MAX_WORKBOOK_BYTES == 25_000_000
    assert resolve_pending.BEA_ARCHIVE_MAX_EXPANDED_BYTES == 100_000_000
    oversized = b"PK\x03\x04" + b"\0" * resolve_pending.BEA_ARCHIVE_MAX_WORKBOOK_BYTES
    assert _read(oversized) == (
        None,
        "the archive workbook exceeds the 25 MB adapter limit",
    )
    monkeypatch.setattr(resolve_pending, "BEA_ARCHIVE_MAX_EXPANDED_BYTES", 1_000)
    assert _read(_workbook()) == (
        None,
        "the archive workbook expands beyond the 100 MB limit",
    )


def test_archive_sheet_xml_limit() -> None:
    sheet = _sheet_xml(_table(), frozenset()).ljust(10_000_001)
    reading, refusal = _read(_workbook(sheet_xml=sheet))
    assert reading is None and refusal and "exceeds size limit" in refusal


def test_workbook_reader_refuses_an_unreviewed_transform() -> None:
    spec = {**_spec(NONRES), "value_transform": {"operation": "multiply", "factor": 1}}
    reading, refusal = resolve_pending.bea_archive_reading(
        WORKBOOK, spec, _archive_spec(NONRES), PERIOD, RELEASE_DAY
    )
    assert reading is None and refusal is not None and "transform" in refusal


@settings(max_examples=200, deadline=None)
@given(st.binary(max_size=4096))
@example(raw=_workbook())
def test_no_bytes_raise_from_the_workbook_reader(raw: bytes) -> None:
    reading, refusal = _read(raw)
    assert (reading is not None) != (refusal is not None)


@settings(max_examples=200, deadline=None)
@given(
    mutation=st.sampled_from(["cell", "shared string", "relationship"]),
    data=st.data(),
)
def test_structured_workbook_mutations(mutation: str, data: st.DataObject) -> None:
    if mutation == "shared string":
        raw = _shared_publication(
            data.draw(st.integers(-2, 2)),
            data.draw(st.one_of(st.just(_table()["A5"]), st.text(max_size=50))),
        )
    elif mutation == "relationship":
        raw = _workbook(
            target=data.draw(
                st.one_of(
                    st.sampled_from(
                        ["/xl/worksheets/sheet1.xml", "worksheets/sheet1.xml"]
                    ),
                    st.text(alphabet="abc./012", max_size=30),
                )
            ),
            target_mode=data.draw(st.sampled_from([None, "Internal", "External"])),
        )
    else:
        reference = data.draw(
            st.sampled_from(["A1", "A2", "A3", "A5", "D8", "E8", "C10", "D10"])
        )
        replacement = data.draw(
            st.one_of(st.none(), st.integers(-10, 900_000), st.text(max_size=50))
        )
        raw = _workbook(_table(**{reference: replacement}))

    reading, refusal = _read(raw)
    assert (reading is not None) != (refusal is not None)


@st.composite
def _numeric_spellings(draw: st.DrawFn) -> tuple[str, Decimal | None]:
    # Bound the exponent so the exact result fits the Decimal test arithmetic.
    text = draw(
        st.from_regex(r"-?[0-9]{1,7}(\.[0-9]{1,5})?([eE][+-]?[0-6])?", fullmatch=True)
    )
    if draw(st.booleans()):
        return text, Decimal(text)
    # Insert a forbidden character anywhere, including inside the exponent.
    at = draw(st.integers(0, len(text)))
    invalid = draw(st.sampled_from(["_", "__", " ", "\t", "４"]))
    return text[:at] + invalid + text[at:], None


@pytest.mark.parametrize(("reference", "series"), [("E10", NONRES), ("E26", RD)])
@settings(max_examples=150, deadline=None)
@given(replacement=_numeric_spellings())
@example(replacement=("4__623657", None))
@example(replacement=("1.23456E+5", Decimal("123456")))
@example(replacement=("123.45", Decimal("123.45")))
def test_structured_numeric_cell_mutations(
    reference: str, series: str, replacement: tuple[str, Decimal | None]
) -> None:
    text, printed = replacement
    raw = _workbook(_table(**{reference: ("n", text)}))
    reading, refusal = _read(raw, series)
    if printed is None:
        assert reading is None and refusal == f"invalid numeric cell at {reference!r}"
    elif printed < 0:
        assert reading is None and refusal and "nonnegative finite" in refusal
    elif printed != printed.quantize(Decimal("0.1")):
        assert reading is None and refusal and "cannot be expressed exactly" in refusal
    else:
        assert refusal is None and reading is not None
        assert reading["printedMillions"] == float(printed)
        assert Decimal(str(reading["value"])) == printed / 1000


@settings(max_examples=100, deadline=None)
@given(
    st.one_of(
        st.integers(min_value=0, max_value=10**13).map(Decimal),
        st.decimals(min_value=0, max_value=10**13, places=2),
    )
)
@example(printed=Decimal("4623657.25"))
@example(printed=Decimal("4623657.1"))
def test_every_printed_value_converts_by_the_registered_transform(
    printed: Decimal,
) -> None:
    reading, refusal = _read(_workbook(_table(E10=("n", str(printed)))))
    if printed != printed.quantize(Decimal("0.1")):
        assert reading is None and refusal is not None and str(printed) in refusal
        return
    assert refusal is None and reading is not None
    assert reading["printedMillions"] == float(printed)
    assert reading["value"] == round(float(printed) * 0.001, 4) + 0.0
    dollars = printed * 10**6
    assert Decimal(str(reading["value"])) * 10**9 == dollars
    if dollars <= ledger_units.MAX_SAFE_INTEGER:
        assert ledger_units.to_base(reading["value"], "usd_billions") == dollars
    else:
        with pytest.raises(ledger_units.LedgerUnitError):
            ledger_units.to_base(reading["value"], "usd_billions")


@settings(max_examples=100, deadline=None)
@given(
    st.dates(min_value=dt.date(2000, 1, 1), max_value=dt.date(2100, 12, 31)).filter(
        lambda day: day != RELEASE_DAY
    )
)
def test_any_other_publication_day_refuses(day: dt.date) -> None:
    line = f"Data published {day:%B} {day.day}, {day.year}"
    reading, refusal = _read(_workbook(_table(A5=line)))
    assert reading is None and refusal is not None and line in refusal


# --- one cell end to end, with BEA's server faked ---------------------------


class FakeArchive:
    """BEA's archive host, serving the Q2 fixtures by exact URL."""

    def __init__(self, responses: dict[str, Any] | None = None) -> None:
        self.calls: list[str] = []
        self.responses = responses or {
            INDEX_URL: (INDEX, INDEX_HEADERS),
            WORKBOOK_URL: (WORKBOOK, WORKBOOK_HEADERS),
        }

    def __call__(self, url: str) -> tuple[bytes, dict[str, str], str, str]:
        self.calls.append(url)
        response = self.responses[url]
        if isinstance(response, BaseException):
            raise response
        body, headers, *final = response
        return body, dict(headers), "2026-08-07T15:00:01Z", final[0] if final else url


def _first_print(
    monkeypatch: pytest.MonkeyPatch,
    archive: FakeArchive,
    series: str = NONRES,
    cache: dict[str, Any] | None = None,
) -> tuple[Any, str, str]:
    monkeypatch.setattr(resolve_pending, "bea_archive_http_get", archive)
    return resolve_pending.bea_archive_first_print(
        _spec(series),
        _archive_spec(series),
        PERIOD,
        RELEASE_DAY,
        {} if cache is None else cache,
    )


def test_first_print_reads_one_index_and_one_workbook_for_both_cells(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = FakeArchive()
    cache: dict[str, Any] = {}
    nonres, _head, _detail = _first_print(monkeypatch, archive, NONRES, cache)
    research, _head, _detail = _first_print(monkeypatch, archive, RD, cache)
    assert archive.calls == [INDEX_URL, WORKBOOK_URL]
    assert (nonres.value, research.value) == (4623.657, 937.772)
    assert nonres.workbook_url == WORKBOOK_URL
    assert nonres.retrieved_at == "2026-08-07T15:00:01Z"
    assert nonres.source_file == (
        "Section5all_xls.xlsx from BEA Data Archive folder Advance_July-30-2026 "
        "(sheet T50305-Q, row 10, column 2026Q2) + the archive index JSON"
    )

    envelope = json.loads(nonres.raw)
    assert nonres.raw.endswith(b"\n")
    assert envelope["schemaVersion"] == "bea_archive_snapshot_v1"
    assert base64.b64decode(envelope["workbook"]["bodyBase64"]) == WORKBOOK
    assert envelope["workbook"]["sha256"] == hashlib.sha256(WORKBOOK).hexdigest()
    assert envelope["workbook"]["headers"]["last-modified"] == (
        "Thu, 30 Jul 2026 13:48:02 GMT"
    )
    assert base64.b64decode(envelope["index"]["bodyBase64"]) == INDEX
    assert envelope["index"]["url"] == INDEX_URL
    assert envelope["derived"] == {
        "period": PERIOD,
        "releaseDay": "2026-07-30",
        "estimateFolder": "Advance_July-30-2026",
        "sourceSeriesId": "T50305:L2",
        "value": 4623.657,
        "printedMillions": 4_623_657.0,
        "sheet": "T50305-Q",
        "row": 10,
        "column": "2026Q2",
        "seriesCode": "A008RC",
        "publishedLine": "Data published July 30, 2026",
    }

    notes = nonres.evidence_notes.format(period=PERIOD, source_url=WORKBOOK_URL)
    assert notes.startswith(f"First print for {PERIOD} read from {WORKBOOK_URL}, ")
    assert '"Data published July 30, 2026"' in notes
    assert "Thu, 30 Jul 2026 13:48:02 GMT, on the release day" in notes
    assert "{" not in notes


def _assert_fetch_failed(
    result: tuple[Any, str, str], resource: str, error_prefix: str
) -> None:
    capture, head, detail = result
    assert capture is None
    assert head == f"BEA ARCHIVE {resource} fetch failed (deferring)"
    assert detail.startswith(error_prefix)
    ref = f"{NONRES}.2026_q2.first_print"
    statuses, _summary = resolution_status.parse_resolver_log(
        f"  {head}: {ref} — {detail}\n", {ref}
    )
    assert (statuses[ref]["state"], statuses[ref]["code"]) == (
        "fetch_failed",
        "SOURCE_UNREACHABLE",
    )


@pytest.mark.parametrize(
    "error",
    [
        urllib.error.URLError("down"),
        urllib.error.HTTPError(INDEX_URL, 503, "busy", {}, None),  # type: ignore[arg-type]
        TimeoutError("read timed out"),
        http.client.IncompleteRead(b"partial"),
    ],
)
def test_a_transport_failure_defers(
    monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    result = _first_print(monkeypatch, FakeArchive({INDEX_URL: error}))
    _assert_fetch_failed(result, "INDEX", type(error).__name__)


def test_invalid_proxy_defers_before_connecting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("https_proxy", "http:/proxy.example:8080")
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.setattr(
        socket,
        "create_connection",
        lambda *args, **kwargs: pytest.fail("unexpected network connection"),
    )
    result = resolve_pending.bea_archive_first_print(
        _spec(NONRES), _archive_spec(NONRES), PERIOD, RELEASE_DAY, {}
    )
    _assert_fetch_failed(result, "INDEX", "ValueError: proxy URL")


def test_a_workbook_transport_failure_defers(monkeypatch: pytest.MonkeyPatch) -> None:
    archive = FakeArchive(
        {INDEX_URL: (INDEX, INDEX_HEADERS), WORKBOOK_URL: ConnectionResetError("rst")}
    )
    capture, head, detail = _first_print(monkeypatch, archive)
    assert capture is None
    assert head == "BEA ARCHIVE WORKBOOK fetch failed (deferring)"
    assert detail == "ConnectionResetError: rst"


def test_an_unposted_quarter_defers(monkeypatch: pytest.MonkeyPatch) -> None:
    archive = FakeArchive({INDEX_URL: (_index([]), INDEX_HEADERS)})
    capture, head, detail = _first_print(monkeypatch, archive)
    assert capture is None
    assert head == "BEA ARCHIVE NOT YET POSTED (deferring)"
    assert archive.calls == [INDEX_URL]
    ref = f"{NONRES}.2026_q2.first_print"
    statuses, _summary = resolution_status.parse_resolver_log(
        f"  {head}: {ref} — {detail}\n", {ref}
    )
    assert statuses[ref]["state"] == "deferred"


@pytest.mark.parametrize(
    ("responses", "fragment"),
    [
        pytest.param(
            {
                INDEX_URL: (
                    _index([QUARTER_ROOT + "Second_August-26-2026"]),
                    INDEX_HEADERS,
                ),
                WORKBOOK_URL: (WORKBOOK, WORKBOOK_HEADERS),
            },
            "Advance folders [], not exactly",
            id="second-only",
        ),
        (
            {INDEX_URL: (INDEX, INDEX_HEADERS, INDEX_URL + "&x=1")},
            "the index request landed on",
        ),
        (
            {
                INDEX_URL: (INDEX, INDEX_HEADERS),
                WORKBOOK_URL: (WORKBOOK, WORKBOOK_HEADERS, WORKBOOK_URL + ".bak"),
            },
            "the workbook request landed on",
        ),
        (
            {
                INDEX_URL: (INDEX, INDEX_HEADERS),
                WORKBOOK_URL: (b"<!DOCTYPE html>", {"content-type": "text/html"}),
            },
            "answered with 'text/html', not a workbook",
        ),
        (
            {
                INDEX_URL: (INDEX, INDEX_HEADERS),
                WORKBOOK_URL: (
                    WORKBOOK,
                    {
                        **WORKBOOK_HEADERS,
                        "last-modified": "Wed, 26 Aug 2026 13:30:00 GMT",
                    },
                ),
            },
            "last modified 2026-08-26, not on the registered release day 2026-07-30",
        ),
        (
            {
                INDEX_URL: (INDEX, INDEX_HEADERS),
                WORKBOOK_URL: (
                    WORKBOOK,
                    {k: v for k, v in WORKBOOK_HEADERS.items() if k != "last-modified"},
                ),
            },
            "carries no Last-Modified header",
        ),
        (
            {
                INDEX_URL: (INDEX, INDEX_HEADERS),
                WORKBOOK_URL: (
                    _workbook(_table(A5="Data published July 31, 2026")),
                    WORKBOOK_HEADERS,
                ),
            },
            "Data published July 31, 2026",
        ),
    ],
)
def test_after_the_release_day_anything_else_refuses(
    monkeypatch: pytest.MonkeyPatch, responses: dict[str, Any], fragment: str
) -> None:
    capture, head, detail = _first_print(monkeypatch, FakeArchive(responses))
    assert capture is None
    assert head == MISSED
    assert detail.startswith(
        "registered release day was 2026-07-30; BEA's archive gives no "
        "first-print custody: "
    )
    assert fragment in detail
    ref = f"{NONRES}.2026_q2.first_print"
    statuses, _summary = resolution_status.parse_resolver_log(
        f"  {head}: {ref} — {detail}\n", {ref}
    )
    assert statuses[ref]["code"] == "FIRST_PRINT_WINDOW_MISSED"


def test_the_host_pin_holds_before_any_request() -> None:
    body, headers, _retrieved_at, final_url, error = resolve_pending.fetch_bea_archive(
        "https://archive.example/histdata/Files/x.xlsx"
    )
    assert body is None and headers == {}
    assert final_url == "https://archive.example/histdata/Files/x.xlsx"
    assert isinstance(error, resolve_pending.BeaArchiveRefusal)
    assert "not in adapter allowlist" in error


_LOOPBACK_BODIES = {"INDEX": INDEX, "WORKBOOK": _workbook()}


def _loopback_first_print(
    monkeypatch: pytest.MonkeyPatch,
    resource: str,
    *,
    status: int = 200,
    headers: tuple[tuple[str, str], ...] = (),
    body: bytes | None = None,
    query: bool = False,
    declare_length: bool = True,
    requested: list[str] | None = None,
    protocol: str = "HTTP/1.0",
    location: Callable[[str], str] | None = None,
    location_fields: tuple[str, ...] = ("Location",),
) -> tuple[Any, str, str]:
    """Vary one response and serve a valid, small body for the other."""

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = protocol

        def do_GET(self) -> None:  # noqa: N802 - HTTP handler API
            name = "INDEX" if self.path.startswith("/index?") else "WORKBOOK"
            if requested is not None:
                requested.append(name)
            raw = _LOOPBACK_BODIES[name]
            fields = headers if name == resource else ()
            if name == resource and location is not None:
                target = location(self.path)
                fields = (*fields, *((field, target) for field in location_fields))
            if name == resource and body is not None:
                raw = body
            self.send_response(status if name == resource else 200)
            for key, value in fields:
                self.send_header(key, value)
            if name == "WORKBOOK":
                self.send_header("last-modified", WORKBOOK_HEADERS["last-modified"])
            if (declare_length or name != resource) and not any(
                key.lower() == "content-length" for key, _ in fields
            ):
                self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    with http.server.HTTPServer(("127.0.0.1", 0), Handler) as server:
        origin = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.delenv("http_proxy", raising=False)
        monkeypatch.delenv("HTTP_PROXY", raising=False)
        monkeypatch.setenv("no_proxy", "*")
        monkeypatch.setattr(
            resolve_pending, "BEA_ARCHIVE_ALLOWED_HOSTS", ("127.0.0.1",)
        )
        monkeypatch.setattr(resolve_pending, "BEA_ARCHIVE_INDEX_URL", origin + "/index")
        monkeypatch.setattr(resolve_pending, "BEA_ARCHIVE_FILES_URL", origin + "/files")
        if query:
            workbook_url = resolve_pending.bea_archive_workbook_url
            monkeypatch.setattr(
                resolve_pending,
                "bea_archive_workbook_url",
                lambda *args: workbook_url(*args) + "?download=1",
            )
        # Allow plain HTTP only on this server. The redirect goes through
        # the real pinned handler and the original host check.
        url_host = resolve_pending._url_host
        monkeypatch.setattr(
            resolve_pending,
            "_url_host",
            lambda url: "127.0.0.1" if url.startswith(origin + "/") else url_host(url),
        )
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            return resolve_pending.bea_archive_first_print(
                _spec(NONRES), _archive_spec(NONRES), PERIOD, RELEASE_DAY, {}
            )
        finally:
            server.shutdown()
            thread.join()


def _assert_http_custody_refusal(result: tuple[Any, str, str], fragment: str) -> None:
    capture, head, detail = result
    assert capture is None and head == MISSED
    assert fragment in detail
    ref = f"{NONRES}.2026_q2.first_print"
    statuses, _summary = resolution_status.parse_resolver_log(
        f"  {head}: {ref} — {detail}\n", {ref}
    )
    assert (statuses[ref]["state"], statuses[ref]["code"]) == (
        "refused",
        "FIRST_PRINT_WINDOW_MISSED",
    )


@pytest.mark.parametrize("resource", ["INDEX", "WORKBOOK"])
@pytest.mark.parametrize("truncate", [True, False], ids=["truncated", "short"])
def test_incomplete_archive_transfer_defers(
    monkeypatch: pytest.MonkeyPatch, resource: str, truncate: bool
) -> None:
    raw = INDEX if resource == "INDEX" else WORKBOOK
    # A complete workbook exactly at the cap can still owe a declared byte.
    monkeypatch.setattr(
        resolve_pending, "BEA_ARCHIVE_MAX_WORKBOOK_BYTES", len(WORKBOOK)
    )
    length = len(raw) if truncate else len(raw) + 1
    result = _loopback_first_print(
        monkeypatch,
        resource,
        headers=(("Content-Length", str(length)),),
        body=raw[:-1] if truncate else raw,
    )
    _assert_fetch_failed(result, resource, "IncompleteRead:")


@pytest.mark.parametrize("resource", ["INDEX", "WORKBOOK"])
@pytest.mark.parametrize(
    ("lengths", "error"),
    [
        (("{size}", "{more}"), "HTTPException:"),
        (("{size}, {more}",), "HTTPException:"),
        (("invalid",), "HTTPException:"),
        (("{more}, {more}",), "IncompleteRead:"),
        (("{less}, {less}",), "HTTPException:"),
    ],
    ids=["conflicting", "coalesced-conflict", "invalid", "short", "excess"],
)
def test_bad_content_length_defers(
    monkeypatch: pytest.MonkeyPatch, resource: str, lengths: tuple[str, ...], error: str
) -> None:
    # The complete body is parseable even when the headers contradict it.
    size = len(_LOOPBACK_BODIES[resource])
    headers = tuple(
        ("Content-Length", field.format(size=size, more=size + 1, less=size - 1))
        for field in lengths
    )
    result = _loopback_first_print(monkeypatch, resource, headers=headers)
    _assert_fetch_failed(result, resource, error)


@pytest.mark.parametrize("resource", ["INDEX", "WORKBOOK"])
@pytest.mark.parametrize(
    "lengths", [("{size}, {size}",), ("{size}", "{size}")], ids=["one-field", "two"]
)
def test_equal_repeated_lengths_resolve(
    monkeypatch: pytest.MonkeyPatch, resource: str, lengths: tuple[str, ...]
) -> None:
    size = len(_LOOPBACK_BODIES[resource])
    capture, _, _ = _loopback_first_print(
        monkeypatch,
        resource,
        headers=tuple(("Content-Length", field.format(size=size)) for field in lengths),
    )
    assert capture is not None and capture.value == 4623.657


def _chunked(raw: bytes) -> bytes:
    half = len(raw) // 2
    chunks = (raw[:half], raw[half:], b"")
    return b"".join(f"{len(part):x}\r\n".encode() + part + b"\r\n" for part in chunks)


@pytest.mark.parametrize("resource", ["INDEX", "WORKBOOK"])
@pytest.mark.parametrize(
    ("chunked", "protocol"),
    [(False, "HTTP/1.0"), (False, "HTTP/1.1"), (True, "HTTP/1.1")],
    ids=["close-delimited", "close-delimited-1.1", "chunked"],
)
def test_complete_response_without_a_length_resolves(
    monkeypatch: pytest.MonkeyPatch, resource: str, chunked: bool, protocol: str
) -> None:
    raw = _LOOPBACK_BODIES[resource]
    capture, _, _ = _loopback_first_print(
        monkeypatch,
        resource,
        headers=(("Transfer-Encoding", "chunked"),) if chunked else (),
        body=_chunked(raw) if chunked else raw,
        declare_length=False,
        protocol=protocol,
    )
    assert capture is not None and capture.value == 4623.657


@pytest.mark.parametrize("resource", ["INDEX", "WORKBOOK"])
@pytest.mark.parametrize("missing", [5, 9], ids=["no-final-chunk", "inside-a-chunk"])
def test_truncated_chunked_response_defers(
    monkeypatch: pytest.MonkeyPatch, resource: str, missing: int
) -> None:
    # The last five bytes are the zero chunk that ends the body.
    result = _loopback_first_print(
        monkeypatch,
        resource,
        headers=(("Transfer-Encoding", "chunked"),),
        body=_chunked(_LOOPBACK_BODIES[resource])[:-missing],
        declare_length=False,
        protocol="HTTP/1.1",
    )
    _assert_fetch_failed(result, resource, "IncompleteRead:")


@pytest.mark.parametrize("resource", ["INDEX", "WORKBOOK"])
def test_complete_response_at_the_cap_resolves(
    monkeypatch: pytest.MonkeyPatch, resource: str
) -> None:
    cap = max(map(len, _LOOPBACK_BODIES.values()))
    monkeypatch.setattr(resolve_pending, "BEA_ARCHIVE_MAX_WORKBOOK_BYTES", cap)
    raw = _LOOPBACK_BODIES[resource].ljust(cap)
    capture, _, _ = _loopback_first_print(monkeypatch, resource, body=raw)
    assert len(raw) == cap
    assert capture is not None and capture.value == 4623.657


@pytest.mark.parametrize("resource", ["INDEX", "WORKBOOK"])
def test_length_with_transfer_encoding_defers(
    monkeypatch: pytest.MonkeyPatch, resource: str
) -> None:
    raw = _LOOPBACK_BODIES[resource]
    # Send a valid chunk so the ambiguity alone prevents a resolution.
    result = _loopback_first_print(
        monkeypatch,
        resource,
        headers=(("Content-Length", str(len(raw))), ("Transfer-Encoding", "chunked")),
        body=f"{len(raw):x}\r\n".encode() + raw + b"\r\n0\r\n\r\n",
        protocol="HTTP/1.1",
    )
    _assert_fetch_failed(result, resource, "HTTPException:")


@pytest.mark.parametrize("resource", ["INDEX", "WORKBOOK"])
def test_oversized_archive_response_refuses(
    monkeypatch: pytest.MonkeyPatch, resource: str
) -> None:
    cap = max(map(len, _LOOPBACK_BODIES.values()))
    monkeypatch.setattr(resolve_pending, "BEA_ARCHIVE_MAX_WORKBOOK_BYTES", cap)
    raw = _LOOPBACK_BODIES[resource].ljust(cap + 2)
    result = _loopback_first_print(monkeypatch, resource, body=raw)
    _assert_http_custody_refusal(result, "oversized")


@pytest.mark.parametrize("resource", ["INDEX", "WORKBOOK"])
@pytest.mark.parametrize("status", [206, 203, 200])
def test_incomplete_or_altered_response_defers(
    monkeypatch: pytest.MonkeyPatch, resource: str, status: int
) -> None:
    # A 206, a 203 or a range alone disqualifies an otherwise valid response.
    size = len(_LOOPBACK_BODIES[resource])
    content_range = ("Content-Range", f"bytes 0-{size - 1}/{size + 1}")
    result = _loopback_first_print(
        monkeypatch,
        resource,
        status=status,
        headers=(content_range,) if status == 200 else (),
    )
    _assert_fetch_failed(result, resource, "HTTPException:")


@pytest.mark.parametrize("status", [304, 302])
def test_http_error_without_destination_defers(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    result = _loopback_first_print(monkeypatch, "INDEX", status=status, body=b"")
    _assert_fetch_failed(result, "INDEX", f"HTTPError: HTTP Error {status}")


@pytest.mark.parametrize("resource", ["INDEX", "WORKBOOK"])
@pytest.mark.parametrize(
    "headers",
    [
        (("Location", ""),),
        (("Location", "\f"),),
        (("URI", ""),),
        (("Location", ""), ("URI", "https://localhost/")),
    ],
    ids=["location", "form-feed", "uri", "location-before-uri"],
)
def test_blank_redirect_destination_defers_at_once(
    monkeypatch: pytest.MonkeyPatch,
    resource: str,
    headers: tuple[tuple[str, str], ...],
) -> None:
    requested: list[str] = []
    result = _loopback_first_print(
        monkeypatch,
        resource,
        status=302,
        headers=headers,
        body=b"",
        requested=requested,
    )
    _assert_fetch_failed(result, resource, "HTTPException: blank archive redirect")
    assert requested.count(resource) == 1


@pytest.mark.parametrize("resource", ["INDEX", "WORKBOOK"])
@pytest.mark.parametrize("destination", ["http://", "https://", "https:", "//", "///"])
def test_hostless_redirect_destination_refuses_at_once(
    monkeypatch: pytest.MonkeyPatch, resource: str, destination: str
) -> None:
    requested: list[str] = []
    result = _loopback_first_print(
        monkeypatch,
        resource,
        status=302,
        headers=(("Location", destination),),
        body=b"",
        requested=requested,
    )
    _assert_http_custody_refusal(
        result, "invalid archive redirect destination: no host"
    )
    assert requested.count(resource) == 1


@pytest.mark.parametrize("resource", ["INDEX", "WORKBOOK"])
@pytest.mark.parametrize(
    "destination", ["/\t/", "/a\x01b", "/a\x7fb"], ids=["tab", "c0", "delete"]
)
def test_redirect_with_a_control_character_refuses_at_once(
    monkeypatch: pytest.MonkeyPatch, resource: str, destination: str
) -> None:
    # urllib reads "/\t/" as "//", the same URL again.
    requested: list[str] = []
    result = _loopback_first_print(
        monkeypatch,
        resource,
        status=302,
        headers=(("Location", destination),),
        body=b"",
        requested=requested,
    )
    _assert_http_custody_refusal(
        result, "invalid archive redirect destination: control character"
    )
    assert requested.count(resource) == 1


_AGAIN = "&again"


def _toggle_again(path: str) -> str:
    return path.removesuffix(_AGAIN) if path.endswith(_AGAIN) else path + _AGAIN


def _a_b_c_b(path: str) -> str:
    # The original URL, then B, then C, then back to B.
    if path.endswith("&b"):
        return path.removesuffix("&b") + "&c"
    if path.endswith("&c"):
        return path.removesuffix("&c") + "&b"
    return path + "&b"


@pytest.mark.parametrize("resource", ["INDEX", "WORKBOOK"])
@pytest.mark.parametrize(
    ("location", "requests"),
    [
        (lambda path: path, 1),
        (lambda path: path + "#again", 1),
        (lambda path: path.rsplit("/", 1)[-1], 1),
        (lambda path: path + "\t", 1),
        (lambda path: path + " ", 1),
        (lambda path: path + "\t ", 1),
        (_toggle_again, 2),
        (_a_b_c_b, 3),
    ],
    ids=[
        "same-path",
        "same-path-with-fragment",
        "relative-self",
        "same-path-trailing-tab",
        "same-path-trailing-space",
        "same-path-trailing-tab-and-space",
        "two-step-loop",
        "loop-to-an-earlier-redirect",
    ],
)
def test_redirect_back_to_a_requested_url_defers_at_once(
    monkeypatch: pytest.MonkeyPatch,
    resource: str,
    location: Callable[[str], str],
    requests: int,
) -> None:
    requested: list[str] = []
    result = _loopback_first_print(
        monkeypatch,
        resource,
        status=302,
        body=b"",
        requested=requested,
        location=location,
    )
    _assert_fetch_failed(
        result, resource, "HTTPException: archive redirect leads back to a URL"
    )
    assert requested.count(resource) == requests


@pytest.mark.parametrize("resource", ["INDEX", "WORKBOOK"])
@pytest.mark.parametrize(
    "location_fields",
    [("URI",), ("Location", "Location")],
    ids=["uri-only", "duplicate-location"],
)
def test_redirect_whitespace_is_trimmed_in_the_field_urllib_reads(
    monkeypatch: pytest.MonkeyPatch, resource: str, location_fields: tuple[str, ...]
) -> None:
    # Untrimmed, urllib would quote the space and request a different URL.
    requested: list[str] = []
    result = _loopback_first_print(
        monkeypatch,
        resource,
        status=302,
        body=b"",
        requested=requested,
        location=lambda path: path + " ",
        location_fields=location_fields,
    )
    _assert_fetch_failed(
        result, resource, "HTTPException: archive redirect leads back to a URL"
    )
    assert requested.count(resource) == 1


@pytest.mark.parametrize(
    ("resource", "text", "respelled"),
    [
        ("INDEX", "%2F", "%2f"),
        ("WORKBOOK", "Section5all", "%53ection5all"),
        ("INDEX", "%5C", "\\"),
        ("WORKBOOK", "/files/", "/x/%2e%2E/files/"),
    ],
    ids=["escape-case", "escaped-letter", "raw-backslash", "escaped-dot-segments"],
)
def test_redirect_to_a_requested_url_spelled_differently_defers_at_once(
    monkeypatch: pytest.MonkeyPatch, resource: str, text: str, respelled: str
) -> None:
    paths: list[str] = []

    def location(path: str) -> str:
        paths.append(path)
        return path.replace(text, respelled)

    result = _loopback_first_print(
        monkeypatch, resource, status=302, body=b"", location=location
    )
    _assert_fetch_failed(
        result, resource, "HTTPException: archive redirect leads back to a URL"
    )
    assert len(paths) == 1 and text in paths[0]


@pytest.mark.parametrize(
    "destination",
    ["../Advance_July-30-2026//Section5all_xls.xlsx", WORKBOOK_URL + ";"],
    ids=["relative-doubled-slash", "trailing-semicolon"],
)
def test_redirect_urllib_rewrites_to_a_requested_url_defers_at_once(
    monkeypatch: pytest.MonkeyPatch, destination: str
) -> None:
    # This records urllib's behavior. It drops the doubled slash and the
    # semicolon before our handler compares URLs, so each different address
    # arrives as the workbook URL already requested.
    requested: list[str] = []

    def https_open(
        _handler: urllib.request.HTTPSHandler, request: urllib.request.Request
    ) -> urllib.response.addinfourl:
        requested.append(request.full_url)
        index = request.full_url == INDEX_URL
        headers = http.client.HTTPMessage()
        for name, value in (
            INDEX_HEADERS if index else {"Location": destination}
        ).items():
            headers[name] = value
        response = urllib.response.addinfourl(
            io.BytesIO(INDEX if index else b""),
            headers,
            request.full_url,
            200 if index else 302,
        )
        response.msg = ""  # urllib reads the reason phrase from here.
        return response

    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setattr(urllib.request.HTTPSHandler, "https_open", https_open)
    result = resolve_pending.bea_archive_first_print(
        _spec(NONRES), _archive_spec(NONRES), PERIOD, RELEASE_DAY, {}
    )
    _assert_fetch_failed(
        result, "WORKBOOK", "HTTPException: archive redirect leads back to a URL"
    )
    assert requested == [INDEX_URL, WORKBOOK_URL]


@pytest.mark.parametrize(
    ("resource", "status", "header", "destination", "fragment"),
    [
        ("INDEX", 302, "Location", "https://localhost/", "not in adapter allowlist"),
        ("WORKBOOK", 302, "Location", "https://localhost/", "not in adapter allowlist"),
        ("INDEX", 302, "Location", "ftps://localhost/", "HTTP Error 302"),
        ("INDEX", 302, "Location", "https://[invalid", "redirect"),
        ("INDEX", 302, "Location", "https://127.0.0.1:bad/", "redirect"),
        ("INDEX", 301, "URI", "https://[invalid", "redirect"),
        ("INDEX", 303, "Location", "https://[invalid", "redirect"),
        ("INDEX", 307, "Location", "https://[invalid", "redirect"),
        ("INDEX", 308, "Location", "https://[invalid", "redirect"),
    ],
)
def test_archive_http_custody_refusals(
    monkeypatch: pytest.MonkeyPatch,
    resource: str,
    status: int,
    header: str,
    destination: str,
    fragment: str,
) -> None:
    result = _loopback_first_print(
        monkeypatch, resource, status=status, headers=((header, destination),), body=b""
    )
    _assert_http_custody_refusal(result, fragment)


@pytest.mark.parametrize(
    ("first", "query"),
    [
        ("Fri, 31 Jul 2026 13:48:02 GMT", False),
        ("Fri, 31 Jul 2026 13:48:02 GMT", True),
        (WORKBOOK_HEADERS["last-modified"], False),
    ],
    ids=["different", "with-query", "identical"],
)
def test_duplicate_workbook_timestamp_refuses(
    monkeypatch: pytest.MonkeyPatch, first: str, query: bool
) -> None:
    # A dict alone would keep only the second, in-window date.
    result = _loopback_first_print(
        monkeypatch, "WORKBOOK", headers=(("Last-Modified", first),), query=query
    )
    _assert_http_custody_refusal(result, "multiple Last-Modified headers")


# --- the main loop -------------------------------------------------------------


def _docket_entry(series: str) -> dict[str, Any]:
    docket = json.loads((ROOT / "scripts" / "docket_series.json").read_text())
    return next(row for row in docket["series"] if row["series"] == series)


def _registration(
    series: str,
    *,
    period: str = "2026-Q2",
    release_day: dt.date = RELEASE_DAY,
    registration_day: dt.date = dt.date(2026, 7, 1),
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    entry = _docket_entry(series)
    target = {
        **entry["extras"],
        "series": series,
        "period": period,
        "catalogSlug": f"unit4-{series.replace('.', '-')}",
        "releaseCalendarUrl": entry["releaseCalendarUrl"],
        "expectedReleaseDate": release_day.isoformat(),
    }
    contract = register_targets.build_contract(target, registration_day)
    envelope = {"targetContentHash": "a" * 64, "contract": contract, "ledgerPin": None}
    forecast = {
        "resolutionDate": release_day.isoformat(),
        "unit": resolve_pending.BEA_RELEASE_ADAPTERS[series]["unit"],
    }
    return contract["dataPointId"], envelope, forecast


def _run_main(
    monkeypatch: pytest.MonkeyPatch,
    registrations: list[tuple[str, dict[str, Any], dict[str, Any]]],
    *,
    today: dt.date,
    now: str,
    archive: Any,
) -> None:
    log = {
        "entries": [
            {"kind": "prediction_recorded", "forecastSlug": f"slug-{index}", **forecast}
            for index, (_ref, _envelope, forecast) in enumerate(registrations)
        ],
        "resolutionLinks": [
            {"status": "pending", "forecastSlug": f"slug-{index}", "targetFactRef": ref}
            for index, (ref, _envelope, _forecast) in enumerate(registrations)
        ],
    }

    class FixedDate(dt.date):
        @classmethod
        def today(cls) -> FixedDate:
            return cls(today.year, today.month, today.day)

    monkeypatch.setattr(resolve_pending.dt, "date", FixedDate)
    monkeypatch.setattr(resolve_pending, "utc_now", lambda: now)
    monkeypatch.setattr(resolve_pending, "load_thesis_log", lambda _url: log)
    monkeypatch.setattr(
        resolve_pending, "ledger_state", lambda *_args: ("", "blob", "b" * 40)
    )
    monkeypatch.setattr(
        resolve_pending,
        "registration_contracts",
        lambda: {ref: envelope for ref, envelope, _forecast in registrations},
    )
    monkeypatch.setattr(resolve_pending, "bea_archive_http_get", archive)
    monkeypatch.setattr(sys, "argv", ["resolve_pending.py", "--dry-run"])


def test_main_resolves_both_q2_cells_from_the_archive_after_the_release_day(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    nonres = _registration(NONRES)
    research = _registration(RD)
    archive = FakeArchive()
    rows: list[dict[str, Any]] = []
    real_fact = resolve_pending.generic_fact

    def record_fact(*args: Any, **kwargs: Any) -> dict[str, Any]:
        row = real_fact(*args, **kwargs)
        rows.append(row)
        return row

    _run_main(
        monkeypatch,
        [nonres, research],
        today=dt.date(2026, 8, 7),
        now="2026-08-07T15:00:00Z",
        archive=archive,
    )
    monkeypatch.setattr(resolve_pending, "generic_fact", record_fact)
    for name in ("fetch_bea_release_page", "fetch_bea_itable_table", "http_request"):
        monkeypatch.setattr(
            resolve_pending,
            name,
            lambda *_args, _name=name, **_kwargs: pytest.fail(
                f"after the release day the live leg must not run ({_name})"
            ),
        )

    assert resolve_pending.main() == 0

    output = capsys.readouterr().out
    assert f"  resolve {nonres[0]} -> 4623.657 usd_billions" in output
    assert f"  resolve {research[0]} -> 937.772 usd_billions" in output
    assert "dry-run: would append 2 row(s)" in output
    assert archive.calls == [INDEX_URL, WORKBOOK_URL]
    assert [row["observed_at"] for row in rows] == ["2026-07-30", "2026-07-30"]
    for row in rows:
        assert row["source"]["url"] == WORKBOOK_URL
        assert row["measure"]["concept_evidence_url"] == WORKBOOK_URL
        assert "BEA's Data Archive folder" in row["measure"]["concept_evidence_notes"]
        assert (
            "Thu, 30 Jul 2026 13:48:02 GMT"
            in (row["measure"]["concept_evidence_notes"])
        )
    # The archive's notes ride on a copy of the spec, never on the adapter.
    assert "evidence_notes" not in resolve_pending.BEA_RELEASE_ADAPTERS[NONRES]


def test_main_on_the_release_day_uses_the_live_leg_not_the_archive(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    nonres = _registration(NONRES)
    _run_main(
        monkeypatch,
        [nonres],
        today=RELEASE_DAY,
        now="2026-07-30T12:31:00Z",
        archive=lambda *_args: pytest.fail("the release day reads the live leg"),
    )
    monkeypatch.setattr(
        resolve_pending,
        "fetch_bea_release_page",
        lambda *_args: (None, "https://www.bea.gov/news", "2026-07-30T12:31:00Z"),
    )

    assert resolve_pending.main() == 0

    output = capsys.readouterr().out
    assert f"  BEA RELEASE fetch failed (deferring): {nonres[0]}" in output
    assert "BEA ARCHIVE" not in output


def test_main_never_reads_the_archive_for_the_ita_stem(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ita = _registration(
        ITA,
        period="2026-Q1",
        release_day=dt.date(2026, 6, 24),
        registration_day=dt.date(2026, 6, 1),
    )
    _run_main(
        monkeypatch,
        [ita],
        today=dt.date(2026, 6, 25),
        now="2026-06-25T09:00:00Z",
        archive=lambda *_args: pytest.fail("the ITA stem has no archive leg"),
    )

    assert resolve_pending.main() == 0

    output = capsys.readouterr().out
    assert (
        f"  FIRST-PRINT WINDOW MISSED (refusing): {ita[0]} — registered release "
        "day was 2026-06-24\n"
    ) in output


def test_main_refuses_a_changed_archive_binding_before_fetch(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ref, envelope, forecast = _registration(NONRES)
    envelope["contract"]["sourceBinding"]["field"] = "other"
    _run_main(
        monkeypatch,
        [(ref, envelope, forecast)],
        today=dt.date(2026, 8, 7),
        now="2026-08-07T15:00:00Z",
        archive=lambda *_args: pytest.fail("a changed binding must refuse first"),
    )

    assert resolve_pending.main() == 0

    output = capsys.readouterr().out
    assert "BINDING/ADAPTER MISMATCH" in output and ref in output


@pytest.mark.parametrize(
    "today", [RELEASE_DAY, dt.date(2026, 8, 7)], ids=["release-day", "archive"]
)
@pytest.mark.parametrize(
    ("start", "end"),
    [("2026-07-30", "2026-07-31"), ("2026-07-29", "2026-07-30")],
)
def test_main_refuses_a_registration_whose_window_is_not_the_release_day(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    start: str,
    end: str,
    today: dt.date,
) -> None:
    ref, envelope, forecast = _registration(NONRES)
    binding = envelope["contract"]["sourceBinding"]
    binding["expectedReleaseWindow"] = {"start": start, "end": end}
    _run_main(
        monkeypatch,
        [(ref, envelope, forecast)],
        today=today,
        now=f"{today}T15:00:00Z",
        archive=lambda *_args: pytest.fail("a drifted window must refuse first"),
    )

    assert resolve_pending.main() == 0

    output = capsys.readouterr().out
    expected = {"start": "2026-07-30", "end": "2026-07-30"}
    assert (
        f"  FORECAST/REGISTERED RELEASE DATE MISMATCH (refusing): {ref} — the "
        f"registered window must be exactly {expected!r}, got "
        f"{binding['expectedReleaseWindow']!r}\n"
    ) in output


@pytest.mark.parametrize(
    ("head", "state"),
    [
        (resolve_pending.BEA_ARCHIVE_INDEX_FAILED, "fetch_failed"),
        (resolve_pending.BEA_ARCHIVE_WORKBOOK_FAILED, "fetch_failed"),
        (resolve_pending.BEA_ARCHIVE_NOT_POSTED, "deferred"),
        (resolve_pending.BEA_ARCHIVE_MISSED, "refused"),
    ],
)
def test_main_prints_each_archive_outcome_under_its_own_literal_head(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    head: str,
    state: str,
) -> None:
    """Each head the leg returns reaches the log as the literal the main loop
    prints for it, and the status parser reads the line back whatever the
    detail holds."""
    ref, envelope, forecast = _registration(NONRES)
    detail = "why: a reason — with the separators a head must never hold"
    _run_main(
        monkeypatch,
        [(ref, envelope, forecast)],
        today=dt.date(2026, 8, 7),
        now="2026-08-07T15:00:00Z",
        archive=lambda *_args: pytest.fail("the archive outcome is faked"),
    )
    monkeypatch.setattr(
        resolve_pending, "bea_archive_first_print", lambda *_args: (None, head, detail)
    )

    assert resolve_pending.main() == 0

    line = f"  {head}: {ref} — {detail}"
    assert line + "\n" in capsys.readouterr().out
    statuses, _summary = resolution_status.parse_resolver_log(line + "\n", {ref})
    assert statuses[ref]["state"] == state


# --- the record a real run appends -------------------------------------------


def _rows_a_run_would_append(
    monkeypatch: pytest.MonkeyPatch,
    registrations: list[tuple[str, dict[str, Any], dict[str, Any]]],
) -> list[tuple[dict[str, Any], Any]]:
    """(row, archive capture) for each cell a dry run resolves."""
    rows: list[dict[str, Any]] = []
    captures: list[Any] = []
    real_fact = resolve_pending.generic_fact
    real_first_print = resolve_pending.bea_archive_first_print

    def record_fact(*args: Any, **kwargs: Any) -> dict[str, Any]:
        row = real_fact(*args, **kwargs)
        rows.append(row)
        return row

    def record_first_print(*args: Any, **kwargs: Any) -> Any:
        result = real_first_print(*args, **kwargs)
        captures.append(result[0])
        return result

    _run_main(
        monkeypatch,
        registrations,
        today=dt.date(2026, 8, 7),
        now="2026-08-07T15:00:00Z",
        archive=FakeArchive(),
    )
    monkeypatch.setattr(resolve_pending, "generic_fact", record_fact)
    monkeypatch.setattr(resolve_pending, "bea_archive_first_print", record_first_print)
    assert resolve_pending.main() == 0
    return list(zip(rows, captures, strict=True))


def test_the_append_gate_accepts_both_archive_rows(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--dry-run`` stops before the append gate, so this carries what a dry
    run resolved through it: the contract check, the base-unit writer (every
    run writes base units) and the response archive."""
    registrations = [_registration(NONRES), _registration(RD)]
    resolved = _rows_a_run_would_append(monkeypatch, registrations)
    monkeypatch.setattr(resolve_pending, "ROOT", tmp_path)
    contracts = {ref: envelope for ref, envelope, _forecast in registrations}
    expected = {
        registrations[0][0]: (NONRES, 4623.657, 4_623_657_000_000),
        registrations[1][0]: (RD, 937.772, 937_772_000_000),
    }
    assert [row["source_record_id"] for row, _capture in resolved] == list(expected)

    for row, capture in resolved:
        ref = row["source_record_id"]
        series, recorded, dollars = expected[ref]
        attached = resolve_pending.attach_resolution_provenance(
            row,
            run_dir=resolve_pending.resolution_run_dir(capture.retrieved_at),
            series_id=str(_spec(series)["series_id"]).replace(":", "-"),
            vintage=RELEASE_DAY.isoformat(),
            raw=capture.raw,
            retrieved_at=capture.retrieved_at,
            ledger_repo_sha="b" * 40,
            target_contracts=contracts,
            extension="json",
        )

        projection = attached["sourceBindingProjection"]
        response_sha256 = hashlib.sha256(capture.raw).hexdigest()
        assert attached["sourceVintage"] == RELEASE_DAY.isoformat()
        assert attached["observed_at"] == RELEASE_DAY.isoformat()
        assert attached["retrievedAt"] == capture.retrieved_at
        assert attached["targetContentHash"] == "a" * 64
        assert attached["responseArchive"]["sha256"] == response_sha256
        assert projection["responseSha256"] == response_sha256
        assert projection["sourceUrl"] == WORKBOOK_URL
        assert (
            attached["assertionVersion"]["id"]
            == resolve_pending.assertion_version(attached)["id"]
        )
        resolve_pending.check_recorded_pair(attached)
        assert attached["value"] == dollars and type(attached["value"]) is int
        assert attached["measure"]["unit"] == projection["unit"] == "usd"
        assert attached["source"]["recorded_value"] == recorded
        assert attached["source"]["recorded_unit"] == "usd_billions"


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (
            "https://APPS.bea.gov/histdata/x.xlsx",
            "https://apps.bea.gov/histdata/x.xlsx",
        ),
        ("HTTPS://apps.bea.gov/x", "https://apps.bea.gov/x"),
        ("https://apps.bea.gov:443/x", "https://apps.bea.gov/x"),
        ("http://apps.bea.gov:80/x", "http://apps.bea.gov/x"),
        ("https://apps.bea.gov", "https://apps.bea.gov/"),
        ("https://apps.bea.gov/x#part", "https://apps.bea.gov/x"),
        ("https://user@apps.bea.gov/x", "https://apps.bea.gov/x"),
        ("https://[::1]:443/x", "https://[::1]/x"),
        ("https://apps.bea.gov/x?p=%2fa%5cb", "https://apps.bea.gov/x?p=%2Fa%5Cb"),
        ("https://apps.bea.gov/%53%5f5%2exlsx", "https://apps.bea.gov/S_5.xlsx"),
        ("https://%41pps%2Ebea.gov/x", "https://apps.bea.gov/x"),
        ("https://apps.bea.gov/x?p=a\\b", "https://apps.bea.gov/x?p=a%5Cb"),
        ("https://apps.bea.gov/a/./b/../x", "https://apps.bea.gov/a/x"),
        ("https://apps.bea.gov/a/%2e%2E/x", "https://apps.bea.gov/x"),
        ("https://apps.bea.gov/../x", "https://apps.bea.gov/x"),
        ("https://apps.bea.gov/a/x/..", "https://apps.bea.gov/a/"),
        ("https://apps.bea.gov/a/.", "https://apps.bea.gov/a/"),
    ],
)
def test_archive_request_key_ignores_what_picks_no_resource(
    first: str, second: str
) -> None:
    key = resolve_pending._bea_archive_request_key
    assert key(first) == key(second)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("https://apps.bea.gov:8443/x", "https://apps.bea.gov/x"),
        ("http://apps.bea.gov:443/x", "https://apps.bea.gov/x"),
        ("http://apps.bea.gov/x", "https://apps.bea.gov/x"),
        ("https://apps.bea.gov/X", "https://apps.bea.gov/x"),
        ("https://apps.bea.gov/x?a=1", "https://apps.bea.gov/x?a=2"),
        ("https://www.bea.gov/x", "https://apps.bea.gov/x"),
        ("https://apps.bea.gov/a%2Fb", "https://apps.bea.gov/a/b"),
        ("https://apps.bea.gov/%2541", "https://apps.bea.gov/A"),
        ("https://apps.bea.gov//x", "https://apps.bea.gov/x"),
        ("https://apps.bea.gov/a/", "https://apps.bea.gov/a"),
        ("https://apps.bea.gov/x?p=/a/../b", "https://apps.bea.gov/x?p=/b"),
    ],
)
def test_archive_request_key_keeps_what_picks_the_resource(
    first: str, second: str
) -> None:
    key = resolve_pending._bea_archive_request_key
    assert key(first) != key(second)


def test_archive_request_key_unescapes_only_unreserved_characters() -> None:
    # The character sets are RFC 3986 sections 2.2 and 2.3.
    def escape(text: str) -> str:
        return "".join(f"%{ord(char):02x}" for char in text)

    key = resolve_pending._bea_archive_request_key
    url = "https://apps.bea.gov/x?p="
    unreserved = string.ascii_letters + string.digits + "-._~"
    reserved = ":/?#[]@!$&'()*+,;="
    assert key(url + escape(unreserved)) == url + unreserved
    kept = escape(reserved + "%")
    assert key(url + kept) == url + kept.upper()
    raw = reserved.replace("#", "")  # A raw # starts the fragment.
    assert key(url + raw) == url + raw
