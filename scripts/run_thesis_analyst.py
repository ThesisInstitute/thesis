#!/usr/bin/env python3
"""Run the versioned thesis.analyst agent and persist full run activity.

The runner is intentionally thin:

1. Build the prompt from agents/thesis-analyst/build_prompt.py, or use the
   inline fast prompt for high-volume release-series runs.
2. Execute Codex CLI through subscription auth, run a custom headless command,
   or read a saved response / mock cell.
3. Extract JSON, normalize the cell shape, and validate the spawned-cell
   contract.
4. Write every activity artifact: prompt, command, stdout, stderr, raw
   response, parsed cells, normalized cells, materialized distribution,
   validation report, and manifest.
5. Launch agent subprocesses with a minimal allowlisted environment and
   redact credential patterns from every captured stream before artifacts
   are written (2026-07-21 env-dump incident).

Usage:
  python3 scripts/run_thesis_analyst.py \
      --series ons.labour.unemployment_rate --period 2026-Q4 \
      --prompt-mode fast \
      --codex-model gpt-5.5

  python3 scripts/run_thesis_analyst.py \
      --series ons.labour.unemployment_rate --period 2026-Q4 \
      --response-file /tmp/codex-output.txt

  python3 scripts/run_thesis_analyst.py \
      --series test.series --period 2030-01 --mock-cell
"""

from __future__ import annotations

import argparse
import codecs
import copy
import errno
import hashlib
import json
import math
import os
import pathlib
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Context
from typing import Any
from urllib.parse import urlparse

from canonical_json import canonical_bytes, canonical_sha256
from generation_tickets import TicketError, ticket_manifest_binding
from history_floor import (
    HISTORY_AVAILABILITY_STATUS,
    HISTORY_FLOOR_AGENT_VERSION,
    canonical_period_identity,
    history_floor_requires_authorization,
    reviewed_history_floor_authorization,
)
from tool_evidence import (
    ENV_SECRET_ASSIGNMENT_RE as ENV_SECRET_ASSIGNMENT_RE,
)
from tool_evidence import (
    JSON_SECRET_FIELD_RE as JSON_SECRET_FIELD_RE,
)
from tool_evidence import (
    REDACTED_PLACEHOLDER as REDACTED_PLACEHOLDER,
)
from tool_evidence import (
    SECRET_TOKEN_RE as SECRET_TOKEN_RE,
)
from tool_evidence import redact_json_value, redact_text

ROOT = pathlib.Path(__file__).resolve().parents[1]
AGENT_ROOT = ROOT / "agents" / "thesis-analyst"
SCRIPTS = ROOT / "scripts"
DEFAULT_RECORD_ROOT = ROOT / "records" / "thesis-analyst"
CDF_POINT_COUNT = 201
INTERVAL_ANCHOR_TRANSFORM_VERSION = "interval_anchor_v1"
AGENT_CDF_TRANSFORM_VERSION = "agent_cdf_v1"
HISTORY_AVAILABILITY_PROMPT_EXAMPLE = {
    "historyAvailability": {
        "status": HISTORY_AVAILABILITY_STATUS,
        "availablePrintCount": 5,
        "detail": (
            "Series began recently; the official source exposes only these five prints."
        ),
    }
}
ANNOUNCEMENT_MCP_SERVER = "thesis_announcement_fetch"
ANNOUNCEMENT_MCP_TOOL = "fetch_official_announcement"
ANNOUNCEMENT_MCP_SCRIPT = SCRIPTS / "announcement_fetch_mcp.py"
ANNOUNCEMENT_MCP_STARTUP_TIMEOUT_SECONDS = 10
ANNOUNCEMENT_MCP_TOOL_TIMEOUT_SECONDS = 30
TOOL_EVIDENCE_MCP_SERVER = "thesis_tool_evidence"
TOOL_EVIDENCE_MCP_TOOLS = (
    "fetch_source", "extract_json", "extract_irs_soi", "calculate"
)
TOOL_EVIDENCE_MCP_STARTUP_TIMEOUT_SECONDS = 10
TOOL_EVIDENCE_MCP_TOOL_TIMEOUT_SECONDS = 45
TOOL_EVIDENCE_NOTE = """
# Captured tool evidence
Use the thesis_tool_evidence MCP tools for source reads and calculations.
fetch_source saves the complete public HTTPS response and returns its call ID,
hash, and a bounded excerpt. extract_json selects a JSON Pointer from a prior
fetch_source response. extract_irs_soi replays the reviewed IRS Table 3.3
parser on a prior captured workbook, selecting the exact series and tax year;
its numeric value is already in the registered unit. calculate evaluates
bounded arithmetic, with named inputs
that can refer to earlier extraction/calculation results by {"callId":"call-0001"}.
Use these tools for the base rate and interval arithmetic, and cite the returned
call IDs in your trace. Keep supplied assumptions and judgment adjustments
explicit. An extraction or calculation replay verifies the operation on its
inputs; it does not independently verify those assumptions or the source's truth.
Tool calls outside this channel, including hosted web search and shell commands,
do not preserve full response receipts here. Say when evidence was not captured.
Never manufacture a tool receipt or describe model-authored text as captured
output. Failed calls remain in the record. Only public, unauthenticated HTTPS
sources are supported; do not send credentials or private URLs to these tools.
"""


def utc_now() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def slugify(value: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", value.lower()).strip("-")
    return slug or "run"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_equal(left: Any, right: Any) -> bool:
    """Compare JSON values without Python's bool/number loose equality."""

    return canonical_bytes(left) == canonical_bytes(right)


def repo_relative(path: pathlib.Path) -> str:
    try:
        return str(path.resolve().relative_to(ROOT))
    except ValueError:
        return str(path.resolve())


def write_artifact(
    out_dir: pathlib.Path,
    artifact_type: str,
    filename: str,
    content: str | bytes,
    created_at: str,
) -> dict[str, Any]:
    path = out_dir / filename
    data = content.encode() if isinstance(content, str) else content
    write_run_bytes(path, data)
    return {
        "artifactType": artifact_type,
        "path": repo_relative(path),
        "sha256": sha256_bytes(data),
        "bytes": len(data),
        "createdAt": created_at,
    }


# ECMAScript toPrecision rounds the exact binary value and, between two equally
# close 12-digit candidates, takes the larger magnitude: Decimal's ROUND_HALF_UP.
# The earlier format(value, ".12g") rounded those ties half-to-even, turning
# 100000.0078125 into 100000.007812 where the site builder writes 100000.007813
# (tests/test_distribution_rounding_parity.py: 39,785 legacy rounding calls
# diverged across 735 of its 1,805 seeded interval inputs).
JS_TO_PRECISION_12 = Context(prec=12, rounding=ROUND_HALF_UP)


def round_distribution_number(value: float) -> float:
    """Match JavaScript Number(value.toPrecision(12)) for every double."""
    # create_decimal_from_float rounds the float's exact value once, and
    # float() of the 12-digit decimal is correctly rounded like Number(string).
    # NaN and the infinities pass through, as they do in JavaScript.
    rounded = JS_TO_PRECISION_12.create_decimal_from_float(value)
    # + 0.0 unifies IEEE signed zeros: Python's json keeps "-0.0" while
    # JSON.stringify drops the sign, so -0 must never reach a sealed record.
    return float(rounded) + 0.0


def unsign_zero(value: Any) -> Any:
    """Map float -0.0 to +0.0 without touching ints or other types."""
    return value + 0.0 if isinstance(value, float) else value


def coalesce_cdf_knots(
    raw_knots: list[tuple[float, float]],
) -> list[tuple[float, float]]:
    knots: list[tuple[float, float]] = []
    for value, probability in sorted(raw_knots):
        if knots and abs(knots[-1][0] - value) < 1e-12:
            # Keep the EARLIER knot's value, as the site's coalesceCdfKnots
            # does: taking the later one moved the whole lower segment when
            # the knots were distinct but within 1e-12 (point - ciLow = 1e-13).
            knots[-1] = (knots[-1][0], max(knots[-1][1], probability))
        else:
            knots.append((value, probability))
    return knots


def interpolate_cdf_probability(
    value: float, raw_knots: list[tuple[float, float]]
) -> float:
    knots = coalesce_cdf_knots(raw_knots)
    if value <= knots[0][0]:
        return knots[0][1]
    for index in range(1, len(knots)):
        previous_value, previous_probability = knots[index - 1]
        current_value, current_probability = knots[index]
        if value <= current_value:
            width = current_value - previous_value
            if width <= 0:
                return current_probability
            ratio = (value - previous_value) / width
            return previous_probability + ratio * (
                current_probability - previous_probability
            )
    return knots[-1][1]


def interval_distribution(cell: dict[str, Any]) -> dict[str, Any]:
    """Port of site buildNumericCdfFromInterval (interval_anchor_v1)."""
    point = float(cell["pointEstimate"])
    ci_low = float(cell["ciLow"])
    ci_high = float(cell["ciHigh"])
    lower_spread = max(abs(point - ci_low), 1e-9)
    upper_spread = max(abs(ci_high - point), 1e-9)
    support_lower = ci_low - lower_spread * 1.5
    support_upper = ci_high + upper_spread * 1.5

    if not math.isfinite(support_lower) or not math.isfinite(support_upper):
        support_lower = point - 1
        support_upper = point + 1
    if support_upper <= support_lower:
        spread = max(abs(point), 1) * 0.1
        support_lower = point - spread
        support_upper = point + spread

    knots = [
        (support_lower, 0.0),
        (ci_low, 0.1),
        (point, 0.5),
        (ci_high, 0.9),
        (support_upper, 1.0),
    ]
    step = (support_upper - support_lower) / (CDF_POINT_COUNT - 1)
    points = []
    for index in range(CDF_POINT_COUNT):
        value = (
            support_upper
            if index == CDF_POINT_COUNT - 1
            else support_lower + step * index
        )
        points.append(
            {
                "value": round_distribution_number(value),
                "probability": round_distribution_number(
                    interpolate_cdf_probability(value, knots)
                ),
            }
        )

    return {
        "format": "numeric_cdf_v1",
        "pointCount": CDF_POINT_COUNT,
        "support": {
            "lower": round_distribution_number(support_lower),
            "upper": round_distribution_number(support_upper),
        },
        "points": points,
        "summary": {
            "pointEstimate": unsign_zero(cell["pointEstimate"]),
            "median": unsign_zero(cell["pointEstimate"]),
            "interval80": {
                "lower": unsign_zero(cell["ciLow"]),
                "upper": unsign_zero(cell["ciHigh"]),
            },
        },
        "provenance": "interval_seeded",
        "transformVersion": INTERVAL_ANCHOR_TRANSFORM_VERSION,
    }


def ladder_distribution(cell: dict[str, Any]) -> dict[str, Any] | None:
    """Port of strategy_comparisons.ladder_distribution at scale 1."""
    ladder = cell.get("thresholdLadder")
    if not isinstance(ladder, dict):
        return None
    try:
        thresholds = [float(value) for value in ladder["thresholds"]]
        probabilities = [float(value) for value in ladder["cumulativeProbabilities"]]
    except (KeyError, TypeError, ValueError):
        return None
    if len(thresholds) != len(probabilities) or len(thresholds) < 3:
        return None

    point = float(cell["pointEstimate"])
    ci_low = float(cell["ciLow"])
    ci_high = float(cell["ciHigh"])
    lower_spread = max(abs(point - ci_low), 1e-9)
    upper_spread = max(abs(ci_high - point), 1e-9)
    support_lower = min(ci_low - lower_spread * 1.5, thresholds[0])
    support_upper = max(ci_high + upper_spread * 1.5, thresholds[-1])

    knots: list[tuple[float, float]] = [(support_lower, 0.0)]
    previous_probability = 0.0
    for threshold, probability in zip(thresholds, probabilities):
        probability = min(max(probability, previous_probability), 1.0)
        if threshold <= knots[-1][0]:
            continue
        knots.append((threshold, probability))
        previous_probability = probability
    if support_upper > knots[-1][0]:
        knots.append((support_upper, 1.0))
    else:
        knots[-1] = (knots[-1][0], 1.0)

    step = (knots[-1][0] - knots[0][0]) / (CDF_POINT_COUNT - 1)
    points = []
    for index in range(CDF_POINT_COUNT):
        value = (
            knots[-1][0] if index == CDF_POINT_COUNT - 1 else knots[0][0] + step * index
        )
        points.append(
            {
                "value": round(value, 10) + 0.0,
                "probability": round(interpolate_cdf_probability(value, knots), 10)
                + 0.0,
            }
        )

    return {
        "format": "numeric_cdf_v1",
        "pointCount": CDF_POINT_COUNT,
        "support": {
            "lower": points[0]["value"],
            "upper": points[-1]["value"],
        },
        "points": points,
        "summary": {
            "pointEstimate": unsign_zero(cell["pointEstimate"]),
            "median": unsign_zero(cell["pointEstimate"]),
            "interval80": {
                "lower": unsign_zero(cell["ciLow"]),
                "upper": unsign_zero(cell["ciHigh"]),
            },
        },
        "provenance": "agent_reported",
        "transformVersion": AGENT_CDF_TRANSFORM_VERSION,
    }


def materialize_run_distributions(
    cells: list[dict[str, Any]],
) -> dict[str, Any] | list[dict[str, Any]]:
    distributions = []
    for cell in cells:
        distribution = ladder_distribution(cell)
        if distribution is None and "thresholdLadder" in cell:
            # The cell DECLARED a quantile contract; degrading it to the
            # interval_seeded transform would mislabel provenance and discard
            # the distribution the run authored. Fail closed instead.
            raise ValueError(
                "cell declares a thresholdLadder that did not materialize; "
                "refusing to fall back to interval_seeded "
                f"(dataPointId={cell.get('dataPointId')!r})"
            )
        distribution = distribution or interval_distribution(cell)
        cell["predictionDistribution"] = distribution
        distributions.append(distribution)
    return distributions[0] if len(distributions) == 1 else distributions


# manifest.json is necessarily self-referential.  Its `manifest` artifact
# entry hashes canonical JSON after removing (1) every manifest artifact entry
# and (2) custodyRootSha256.  custody_root.json instead hashes the complete
# pre-root manifest, including that explicitly-excluded self entry.  These are
# the only exclusions; verify_custody.py implements the same transformation.
MANIFEST_HASH_MODE = (
    "canonical-json-v1; exclude artifacts where artifactType=manifest and "
    "exclude custodyRootSha256"
)
CUSTODY_INVENTORY_VERSION = 2


def manifest_self_hash_payload(manifest: dict[str, Any]) -> dict[str, Any]:
    payload = copy.deepcopy(manifest)
    payload.pop("custodyRootSha256", None)
    payload["artifacts"] = [
        artifact
        for artifact in payload.get("artifacts", [])
        if artifact.get("artifactType") != "manifest"
    ]
    return payload


def _artifact_path(out_dir: pathlib.Path, ref: dict[str, Any]) -> pathlib.Path:
    path = pathlib.Path(str(ref["path"]))
    candidate = path if path.is_absolute() else ROOT / path
    if candidate.exists():
        return candidate
    return out_dir / path.name


def custody_artifact_entry(
    out_dir: pathlib.Path, ref: dict[str, Any]
) -> dict[str, Any]:
    path = _artifact_path(out_dir, ref)
    raw = read_run_bytes(path)
    entry: dict[str, Any] = {
        "artifactType": ref["artifactType"],
        "path": path.name,
        "bytes": len(raw),
        "sha256": sha256_bytes(raw),
    }
    if path.suffix == ".json":
        entry["canonicalJsonSha256"] = canonical_sha256(json.loads(raw))
    return entry


def build_custody_root(
    out_dir: pathlib.Path,
    refs: list[dict[str, Any]],
    manifest_without_root: dict[str, Any],
) -> dict[str, Any]:
    entries = [
        custody_artifact_entry(out_dir, ref)
        for ref in refs
        if ref.get("artifactType") != "manifest"
    ]
    return {
        "schemaVersion": "thesis_custody_root_v1",
        "custodyInventoryVersion": CUSTODY_INVENTORY_VERSION,
        "runMode": "analyst",
        "hashAlgorithm": "sha256",
        "canonicalJson": (
            "UTF-16 code-unit key order; ECMAScript JSON number/string encoding"
        ),
        "artifacts": entries,
        "manifestWithoutCustodyRoot": {
            "path": "manifest.json",
            "excludedField": "custodyRootSha256",
            "canonicalJsonSha256": canonical_sha256(manifest_without_root),
        },
    }


def finalize_manifest(
    out_dir: pathlib.Path,
    run_at: str,
    manifest: dict[str, Any],
    refs: list[dict[str, Any]],
    *,
    checkout_sha: str | None = None,
    generation_ticket: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Write custody_root.json, then perform the one final manifest write."""

    if checkout_sha is not None:
        manifest["checkoutSha"] = checkout_sha
    if generation_ticket is not None:
        manifest["generationTicket"] = ticket_manifest_binding(generation_ticket)
    manifest["custodyInventoryVersion"] = CUSTODY_INVENTORY_VERSION
    manifest["runMode"] = "analyst"
    manifest["manifestHashSemantics"] = MANIFEST_HASH_MODE
    self_payload = manifest_self_hash_payload(manifest)
    self_bytes = canonical_bytes(self_payload)
    manifest_ref = {
        "artifactType": "manifest",
        "path": repo_relative(out_dir / "manifest.json"),
        "sha256": sha256_bytes(self_bytes),
        "bytes": len(self_bytes),
        "createdAt": run_at,
        "hashMode": MANIFEST_HASH_MODE,
    }
    manifest["artifacts"] = [*refs, manifest_ref]

    custody_root = build_custody_root(out_dir, refs, manifest)
    custody_path = out_dir / "custody_root.json"
    write_run_bytes(custody_path, (json.dumps(custody_root, indent=2) + "\n").encode())
    manifest["custodyRootSha256"] = canonical_sha256(custody_root)
    write_run_bytes(
        out_dir / "manifest.json", (json.dumps(manifest, indent=2) + "\n").encode()
    )
    return manifest


def load_prompt_builder():
    sys.path.insert(0, str(AGENT_ROOT))
    try:
        import build_prompt  # type: ignore

        return build_prompt
    finally:
        if sys.path[0] == str(AGENT_ROOT):
            sys.path.pop(0)


def build_prompt(series: str, period: str, conditional: str | None) -> tuple[str, dict]:
    builder = load_prompt_builder()
    return builder.build(series, period, conditional), builder.agent_meta()


def build_run_prompt(
    series: str,
    period: str,
    conditional: str | None,
    mode: str,
    target_context: dict[str, Any] | None = None,
    ticket: dict[str, str] | None = None,
    network_tools: bool = False,
    tool_evidence: bool = False,
) -> tuple[str, dict]:
    prompt, meta = _build_run_prompt(
        series, period, conditional, mode, target_context, ticket, network_tools
    )
    if tool_evidence:
        prompt = f"{prompt}\n{TOOL_EVIDENCE_NOTE}"
    return prompt, meta


def _build_run_prompt(
    series: str,
    period: str,
    conditional: str | None,
    mode: str,
    target_context: dict[str, Any] | None = None,
    ticket: dict[str, str] | None = None,
    network_tools: bool = False,
) -> tuple[str, dict]:
    prompt, meta = build_prompt(series, period, conditional)
    target_context_block = format_target_context(target_context)
    ticket_block = format_generation_ticket(ticket)
    if mode == "full":
        if target_context_block:
            prompt = f"{prompt}\n\n{target_context_block}"
        if ticket_block:
            prompt = f"{prompt}\n\n{ticket_block}"
        if network_tools:
            prompt = f"{prompt}\n\n# Network access\n{NETWORK_TOOLS_NOTE.strip()}\n"
        return prompt, meta
    if mode == "fast":
        return (
            build_fast_prompt(
                series,
                period,
                conditional,
                meta,
                target_context,
                ticket,
                network_tools=network_tools,
            ),
            meta,
        )
    if mode == "ladder":
        # The ladder lane is a distinct agent on the scoreboard: same base
        # prompt and tool policy, different elicitation protocol.
        ladder_meta = {**meta, "agent": f"{meta['agent']}.ladder"}
        return (
            build_ladder_prompt(
                series,
                period,
                conditional,
                meta,
                target_context,
                ticket,
            ),
            ladder_meta,
        )
    if mode == "ladder_v2":
        # Same ladder elicitation, quantile-native derivation contract —
        # its own agent identity so the protocols stay separable on the
        # scoreboard.
        ladder_meta = {**meta, "agent": f"{meta['agent']}.ladder_v2"}
        return (
            build_ladder_v2_prompt(
                series,
                period,
                conditional,
                meta,
                target_context,
                ticket,
            ),
            ladder_meta,
        )
    raise ValueError(f"Unsupported prompt mode {mode!r}")


def format_target_context(target_context: dict[str, Any] | None) -> str:
    if not target_context:
        return ""
    keys = [
        "catalogSlug",
        "country",
        "targetUnit",
        "dataPointId",
        "resolutionDate",
        "publishedResolutionDate",
        "resolutionDateBasis",
        "expectedReleaseWindow",
        "resolutionSource",
        "resolutionSourceUrl",
        "resolutionRule",
        "resolutionPolicy",
        "sourceBinding",
        "targetRegistrationPath",
        "targetContentHash",
        "registrationCommit",
        "registeredAtUtc",
        "conditional",
    ]
    unit_sentence = (
        "The cell's unit must equal targetUnit below byte-for-byte, even "
        "when it is not a member of the contract's exploratory unit menu. "
        if target_context.get("targetUnit")
        else ""
    )
    lines = [
        "# Canonical ledger target context",
        "Use these ledger fields as the target contract for slug, unit, "
        f"dataPointId, resolutionDate, and resolver text. {unit_sentence}"
        "If you find a "
        "concrete ledger error, keep the forecast tied to the same target and "
        "state the discrepancy in reasoning rather than silently changing the "
        "target.",
    ]
    for key in keys:
        value = target_context.get(key)
        if value not in (None, ""):
            lines.append(f"- {key}: {json.dumps(value, sort_keys=True)}")
    if target_context.get("anchors"):
        lines += [
            "",
            "Reviewed anchors are cross-checks, not the full historical reference "
            "class or a history-floor waiver. Fetch at least six distinct "
            "canonical official prints when available, including earlier "
            "years if the recent table exposes fewer. Do not count an anchor "
            "as a fetched print without its official source.",
        ]
    published_date = target_context.get("publishedResolutionDate")
    if target_context.get("comparisonTarget") is True and published_date not in (
        None,
        "",
    ):
        lines += [
            "",
            "# Comparison target contract (machine checked)",
            "This run is a strategy comparison against an already published "
            "forecast. The sealed cell's resolutionDate, resolutionSource, "
            "resolutionSourceUrl and resolutionRule are pinned to that "
            "forecast's published resolver; publishedResolutionDate "
            f"{json.dumps(published_date)} is its resolver date. Still verify "
            "the official release schedule this run and state any discrepancy "
            "in reasoning rather than changing the target.",
        ]
    if target_context.get("resolutionDateBasis") == "resolve-by-bound":
        bound = target_context.get("resolutionDate")
        announcement_url = (target_context.get("sourceBinding") or {}).get("sourceUrl")
        lines += [
            "",
            "# Resolve-by-bound target contract (machine checked)",
            f"- registeredResolveByBound: {json.dumps(bound)}",
            f"- officialAnnouncementUrl: {json.dumps(announcement_url)}",
            "The bound and expected release window are Thesis lab "
            "commitments, not timing claims made by the announcement. The "
            "announcement authenticates methodology identity only; it does "
            "not establish the bound or expected release window. This is an "
            "outer bound, not a scheduled release day. resolutionDate must "
            "byte-echo the registered resolve-by bound; never infer a more "
            "specific day from cadence.",
            "resolutionSourceUrl must byte-echo officialAnnouncementUrl. "
            f"Call `{ANNOUNCEMENT_MCP_SERVER}.{ANNOUNCEMENT_MCP_TOOL}` with "
            "that exact URL. The publisher authenticates the structured "
            "draft/final tool event; a reasoning-token claim, search result, "
            "same-host page, or prose citation cannot substitute for it.",
            "Base rate during a methodology transition: while NO official "
            "print under the announced revised methodology exists — "
            "including revised historical or backcast estimates — the "
            "CURRENT official series is the admissible base rate: fetch it "
            "from its official source, name its vintage explicitly, and "
            "state the announced transition as the regime consideration in "
            "the sigma step. Do not refuse for lack of the unpublished "
            "revised series, and do not fabricate or pre-apply revision "
            "adjustments. The moment any revised-methodology official "
            "print exists, revised prints are required and "
            "old-methodology history stops being admissible.",
        ]
    if (target_context.get("sourceBinding") or {}).get(
        "releasePolicy"
    ) == "registered_query_snapshot":
        binding = target_context.get("sourceBinding") or {}
        transform = binding.get("transform") or {}
        request_method = str(transform.get("requestMethod") or "GET").upper()
        if request_method == "GET":
            # GET bindings carry the period slot in the URL itself.
            execution = (
                "substitute each prior period into "
                f"sourceBinding.sourceUrl ({json.dumps(binding.get('sourceUrl'))}) "
                "and GET it"
            )
        else:
            execution = (
                "substitute each prior period into sourceBinding.transform's "
                f"request template and {request_method} it to "
                f"{json.dumps(binding.get('sourceUrl'))}"
            )
        lines += [
            "",
            "# Registered-query series (machine checked)",
            "This series is DEFINED by the registered query in "
            "sourceBinding — no published table or headline page exists "
            "for it, so agency profile totals and search-result summaries "
            "are the WRONG series. Fetch historicalContext by executing "
            f"the exact registered query for each prior period: {execution}, "
            "then read the value at sourceBinding.field and apply "
            "sourceBinding.transform's operation and factor. History "
            "values obtained any other way will fail anchor validation, "
            "and a cell without historicalContext fails normalization — "
            "if the query cannot be executed, refuse with the fetch "
            "evidence rather than omitting history or substituting a "
            "broader aggregate.",
        ]
    adapter = (target_context.get("sourceBinding") or {}).get("adapter")
    fetch_command = BASE_RATE_FETCH_COMMANDS.get(adapter)
    series = target_context.get("series")
    if adapter == "irs-soi-pub1304" and isinstance(series, str) and series:
        lines += [
            "",
            "# Resolution-grade base-rate fetch (captured workbook extraction)",
            "For each of the latest six published tax years, call fetch_source "
            "on https://www.irs.gov/pub/irs-soi/YYin33ar.xls (YY is the "
            "two-digit tax year), then use that returned call ID in:",
            fetch_command.format(series=series),
            "The tool replays the registered adapter against the complete "
            "captured bytes and returns rawValue plus value in the target "
            "unit. Use value directly; do not apply the transform twice. "
            "Use the extraction call IDs as calculate inputs for the base "
            "rate and interval arithmetic. Preserve the exact extracted "
            "values and year identities in historicalContext through review "
            "and revision. A binary fetch excerpt is not a parsed table. "
            "Do not guess a value from it or substitute a rounded bulletin "
            "number. Parser errors describe an extraction failure, not "
            "unavailability of that official year. Record the refusal and "
            "keep the run failed if canonical history cannot be extracted. "
            "Four verified anchors do not mean only four years exist. "
            "Fetch earlier official workbooks to retain at least six "
            "canonical prints; do not replace them with a history waiver.",
            "Use these MCP calls in the native captured lane; shell network "
            "access and package installation are unavailable there.",
        ]
        if series == "irs.actc.total_claims":
            lines.append(
                "This count is TOTAL ACTC claiming returns at the reviewed "
                "plain Additional child tax credit concept header. The "
                "separate refundable portion and used to offset other taxes "
                "columns are different subsets; never substitute them."
            )
    elif fetch_command and isinstance(series, str) and series:
        lines += [
            "",
            "# Resolution-grade base-rate fetch (run this — do not substitute)",
            "The registered adapter's own parser is runnable in this "
            "workspace, and its output IS the series this target resolves "
            "against: history fetched any other way (summaries, bulletins, "
            "line-item estimates, adjacent products) fails anchored "
            "validation even when it is a real official series. For each of "
            "the most recent published periods (fetch at least the latest "
            "six), run:",
            fetch_command.format(series=series),
        ]
    return "\n".join(lines)


def format_generation_ticket(ticket: dict[str, str] | None) -> str:
    """Render the nonce block binding post-mint assembly of public artifacts."""

    if ticket is None:
        return ""
    # The exact context shape, canonical path, and nonce are validated before
    # prompt construction. Calling the manifest projection here keeps prompt
    # reconstruction and manifest stamping on one validation contract.
    ticket_manifest_binding(ticket)
    return (
        f"# Generation ticket\nticket: {ticket['ticketId']}\nnonce: {ticket['nonce']}\n"
    )


# Per-adapter base-rate recipes. IRS uses captured MCP workbook extraction
# because bounded native strategy runs cannot use shell HTTP or install parsers.
# Other adapters retain their operator commands. Periods are selected by the
# agent from published official files; anchor values are never injected.
BASE_RATE_FETCH_COMMANDS = {
    "eia-dnav-xls": (
        "  pip install --user xlrd==2.0.1 >/dev/null 2>&1; "
        "python3 -c \"import sys; sys.path.insert(0, 'scripts'); "
        "import resolve_pending as r; "
        "print(r.eia_dnav_fetch_year("
        "r.EIA_DNAV_ADAPTERS['{series}'], 'PERIOD')[0])\""
        "   # PERIOD = an annual reference year like 2024"
    ),
    "irs-soi-pub1304": (
        '  extract_irs_soi({{"sourceCallId":"FETCH_CALL_ID",'
        '"seriesId":"{series}","year":"YYYY"}})'
        "   # YYYY is that workbook's four-digit tax year"
    ),
    "fsa-crp-monthly-summary": (
        "  python3 -c \"import sys; sys.path.insert(0, 'scripts'); "
        "import resolve_pending as r; "
        "print(r.fsa_crp_fetch_period("
        "r.FSA_CRP_ADAPTERS['{series}'], 'PERIOD')[0])\""
        "   # PERIOD = a month like 2026-04"
    ),
}


# Injected into agent prompts only when the runner grants sandbox network
# access (--codex-network). The 2026-07-24 broadband incident is the origin:
# with network blocked, the hosted web-search tool failing ("Cache miss"),
# and the contract demanding fetched numbers, four consecutive runs invented
# "fetched" ACS values. Those values match no published ACS vintage at all
# (~3.4 points below the true 1-year series, ~1 point above the 5-year),
# and their cited raw counts are wrong by up to 2.3 million — fabrication,
# not a vintage mix-up. The note pairs the capability with the honesty
# contract: values come from echoed fetch output or the run fails honestly.
NETWORK_TOOLS_NOTE = (
    "Outbound network access is enabled for this run: you may also run "
    "curl -sS against official public data endpoints (agency APIs, data "
    "portals, release calendars). Run each fetch so its raw response — or "
    "the exact excerpt containing every value you use — is echoed in the "
    "command output, and read fetched values only from that echoed "
    "content. Never take table values from web-search result summaries or "
    "from memory. If a fetch fails or returns an empty body, say so in a "
    "text step and stop; a run that cannot fetch its base rate must fail "
    "honestly rather than substitute remembered values. "
)


def build_fast_prompt(
    series: str,
    period: str,
    conditional: str | None,
    meta: dict[str, Any],
    target_context: dict[str, Any] | None = None,
    ticket: dict[str, str] | None = None,
    width_discipline: str = "sigma",
    mode_label: str = "fast",
    network_tools: bool = False,
    include_conditional_policy_chain: bool = True,
) -> str:
    """Compact prompt for scheduled public-release batches.

    The full prompt is better for one-off reasoning audits. This one is for
    scale: it inlines the contract while allowing optional read-only access to
    local repo context, prior runs, packs, and traces.

    width_discipline picks the machine-checkable interval-derivation contract:
    "sigma" (default) demands the literal "sigma = X" + 1.28*sigma arithmetic;
    "ladder_quantiles" (ladder_v2) demands the interval be read off the
    elicited ladder with the interpolated percentiles stated literally.
    """

    schema = {
        "slug": "kebab-case-unique-vs-catalog",
        "country": "US|UK|CA|AU|EA|JP",
        "type": "conditional" if conditional else "data",
        **(
            {"conditionalOn": "the registered conditional text, byte-for-byte"}
            if conditional
            else {}
        ),
        "title": "Short display title",
        "question": "Exact agency series, period, adjustment, first print",
        # A preregistered target's unit is part of the immutable contract
        # and validation requires the cell to echo it exactly. The enum is
        # only a menu for unregistered exploratory runs — presenting it to
        # a registered run whose unit is not a member (the 2026-08-07 DoD
        # pair's "billions USD") instructs the model to fail validation.
        "unit": (
            "the registered targetUnit, byte-for-byte"
            if target_context and target_context.get("targetUnit")
            else (
                "percent|count|thousands|millions|usd|usd_millions|"
                "usd_billions|gbp_billions|million_cubic_feet|ratio|"
                "percent_growth"
            )
        ),
        "pointEstimate": 0,
        "ciLow": 0,
        "ciHigh": 0,
        "confidence": 0.8,
        "resolutionDate": "YYYY-MM-DD",
        "resolutionSource": "Official agency release",
        "resolutionSourceUrl": "https://official-source.example",
        "resolutionRule": "First-print rule with rounding and revision policy",
        "dataPointId": "agency.dataset.concept.period.first_print",
        "historicalContext": [
            {
                "period": {"type": "month", "value": "2026-04"},
                "label": "Human-readable period label",
                "value": 0,
            }
        ],
        "drivers": ["short driver phrases"],
        "sourceContext": ["https://urls-actually-used"],
        "runAt": "date -u +%Y-%m-%dT%H:%M:%SZ",
        "reasoning": [
            {"kind": "heading", "text": "Forecast title"},
            {"kind": "text", "text": "Framing and exact resolver"},
            {
                "kind": "tool",
                "tool": "official.lookup",
                "call": "source lookup description",
                "result": "fetched numbers",
            },
            {"kind": "math", "text": "point and 80% interval calculation"},
            {"kind": "forecast", "point": 0, "ciLow": 0, "ciHigh": 0},
        ],
    }
    domain_notes = "\n".join(f"- {line}" for line in fast_domain_notes(series))
    # The label matches the cell field exactly: a snake_case conditional_on
    # label taught models to emit a snake_case key, which the byte-exact
    # conditionalOn validation then refused (thesis#115).
    conditional_line = (
        (
            f"- conditionalOn: {conditional}\n"
            "  Your cell's `conditionalOn` field must repeat this text "
            "byte-for-byte; the registry gates on the exact string.\n"
        )
        if conditional
        else "- conditionalOn: null\n"
    )
    conditional_policy_chain = (
        "# Conditional policy chain (required)\n"
        "- Decompose the policy effect into: (a) the touched population, "
        "including a fetched count; (b) propagation to the measured quantity, "
        "anchored to at least one fetched study, program evaluation, or natural "
        "experiment cited by URL; (c) offsetting responses; and (d) timing or "
        "lag relative to the resolution period.\n"
        "- Add one reasoning step whose text begins exactly `Policy chain:`. "
        "Name every fetched precedent URL in that step and repeat each URL "
        "exactly in sourceContext.\n"
        "- If no fetched precedent is available, the `Policy chain:` step must "
        "instead contain the exact phrase `no fetched precedent`, state a "
        "numeric bound and label the policy term low-confidence; use the "
        "explicit form `policy term bound: [LOW, HIGH] UNIT; policy term is "
        "low-confidence`.\n\n"
        if conditional and include_conditional_policy_chain
        else ""
    )
    target_context_block = format_target_context(target_context)
    target_context_text = f"{target_context_block}\n\n" if target_context_block else ""
    ticket_block = format_generation_ticket(ticket)
    ticket_text = f"{ticket_block}\n" if ticket_block else ""
    bounded_target = (target_context or {}).get(
        "resolutionDateBasis"
    ) == "resolve-by-bound"
    if bounded_target:
        resolution_source_rule = (
            "- resolutionSourceUrl must byte-echo the registered official "
            "methodology-announcement URL shown in the bounded target "
            "context. Use the "
            f"`{ANNOUNCEMENT_MCP_SERVER}.{ANNOUNCEMENT_MCP_TOOL}` tool on "
            "that exact URL; put any separately fetched resolving table or "
            "data-artifact URL in sourceContext.\n"
        )
        resolution_date_rule = (
            "- resolutionDate must byte-echo the registered Thesis "
            "lab-committed resolve-by bound shown in the target context. It "
            "is an outer bound, not a scheduled release day; the official "
            "announcement does not establish it, and you must not infer a "
            "more specific date from cadence.\n"
        )
    else:
        resolution_source_rule = (
            "- resolutionSourceUrl must be the most specific stable page for "
            "the exact series (release page, table, or databrowser query "
            "with the series code), never a portal or theme landing page; "
            "state the series code or table id in a text step when one "
            "exists.\n"
        )
        resolution_date_rule = (
            "- resolutionDate must be verified from an official release "
            "calendar or announcement schedule this run. Do not infer it "
            "from cadence.\n"
        )
    return (
        "# Thesis analyst fast public-release run\n\n"
        "Return exactly one JSON object and no Markdown. Do not wrap it in a "
        "code fence.\n\n"
        "# Context access\n"
        "You may inspect the local repository/workspace when useful. This is "
        "optional, not required. Useful read-only context can include "
        "docs/cell-contract.md, site/src/data/forecast-cells.ts, "
        "site/src/data/ledger-targets.ts, prediction packs, generated "
        "comparison data, records/thesis-analyst run manifests, full activity "
        "artifacts, prior reasoning traces, and model-candidate files. You may "
        "run read-only commands such as rg, sed, cat, find, git log/status/show, "
        "`date -u +%Y-%m-%dT%H:%M:%SZ`, and short inline arithmetic commands. "
        + (NETWORK_TOOLS_NOTE if network_tools else "")
        + "Local context is admissible only when it is a public repository "
        "artifact, a published Thesis record, or a generated file derived from "
        "public official sources. Do not use private meeting notes, call "
        "transcripts, email/chat content, pasted attachments, personal notes, "
        "or other non-public local files as forecast evidence, source context, "
        "or tool-call provenance. If such material is present on disk, ignore "
        "it; if a prior run cites it, treat that run as tainted for evidence "
        "purposes. "
        "Do not modify files. Treat prior forecasts as historical forecasts or "
        "strategy context, not as ground-truth outcomes. If prior runs affect "
        "your forecast, briefly state the update from the previous run; if they "
        "do not matter, ignore them. Existing catalog pointEstimate, ciLow, "
        "and ciHigh values are not official evidence for a new forecast; use "
        "local catalog context to verify target identity/resolver fields only "
        "unless explicitly auditing an existing forecast.\n\n"
        "Goal: produce one auditable forecast for an automatically resolvable "
        "government/public statistical release. Resolve on the first official "
        "print unless the series itself is a policy decision level after an "
        "announcement.\n\n"
        "# Question spec\n"
        f"- series: {series}\n"
        f"- period: {period}\n"
        f"{conditional_line}\n"
        f"{conditional_policy_chain}"
        f"{target_context_text}"
        f"{ticket_text}"
        "# Source hints\n"
        f"{domain_notes}\n\n"
        "# Default promoted forecasting practices\n"
        "- Resolve the exact first-print target before inside-view evidence.\n"
        "- Fetch and state the recent official-source reference class: at "
        "least 6 distinct prints are MANDATORY whenever the official source "
        "exposes them.\n"
        "- Anchor on the outside-view base rate before current-release "
        "adjustments.\n"
        "- Separate level, momentum, one-off, and policy-mechanism effects "
        "before combining them.\n"
        "- Include one public reasoning step beginning "
        '"Prior/update/interval:" that names the model or persistence prior, '
        "historical sample, adjustment components, interval method, and final "
        "implied bounds.\n"
        "- For strict first-print or original-vintage targets, keep the "
        "ledger resolver in substance and do not add same-day correction or "
        "release-day grace exceptions unless the target rule includes them.\n"
        + (
            "- Size the 80% interval from realized dispersion and SHOW the "
            "arithmetic in the Prior/update/interval step: compute sigma from "
            "the fetched history (successive changes for level/rate series; "
            "the values themselves for change/flow series), state it "
            'literally as "sigma = X", and derive the half-width as roughly '
            "1.28*sigma. If you widen or narrow beyond about 0.75x-1.75x of "
            "that half-width, state the regime or mechanism reason in the "
            "same step. Never default to a round hedged band.\n"
            if width_discipline == "sigma"
            else "- Size the 80% interval by reading it off your elicited "
            "threshold ladder, and SHOW the derivation in the 'Ladder:' math "
            "step: state the interpolated values literally as '10th "
            "percentile at X', 'median at Y', and '90th percentile at Z'. "
            "Ground the rung placement in the fetched reference-class "
            "history (state which fetched values anchored the rung span in "
            "the Prior/update/interval step). Never default to a round "
            "hedged band.\n"
        )
        + "- When a release has variants (gross vs smoothed/synthetic, SA vs "
        "NSA, flash vs final), the resolution rule must name the variant and "
        "every anchor and historical value must come from that same variant; "
        "say so once in a text step.\n"
        f"{resolution_source_rule}"
        "- Name concrete upside, downside, and outside-the-interval scenarios, "
        'using the literal phrases "upside risk", "downside risk", and '
        '"outside the interval" (or "would land above/below the interval") so '
        "the falsification step is machine-checkable.\n\n"
        "# Required JSON shape\n"
        f"{json.dumps(schema, indent=2)}\n\n"
        "# Validation rules\n"
        "- Use confidence 0.8 exactly.\n"
        "- ciLow < pointEstimate < ciHigh, except discrete policy-rate "
        "targets may put the modal point at an interval edge if needed.\n"
        "- historicalContext must contain at least 6 distinct numeric fetched "
        "prints. Every entry needs a canonical period object: type month with "
        "YYYY-MM, quarter with YYYY-Q1..Q4, year/fiscal_year with YYYY, or "
        "week_ending with YYYY-MM-DD. Its label must unambiguously name that "
        "same period. The whole trimmed label must be one closed printable-ASCII "
        "form: YYYY-MM, Month YYYY, YYYY Month, YYYY-QN, YYYY QN, QN YYYY, "
        "YYYY, calendar year YYYY, FY2026, fiscal year YYYY, YYYY-MM-DD, or "
        "week ending YYYY-MM-DD. Never add source names, first-print or revision "
        "prose, ranges, or a second period cue to the label. Relative, "
        "contradictory, non-ASCII, and multi-period labels refuse. Alternate "
        "labels do not make duplicate canonical periods distinct. "
        "Validation refuses fewer unless the sealed checkout carries the "
        "reviewed authorization below.\n"
        "- Only when the official source exposes fewer than 6 prints, fetch "
        "all available prints and add this top-level audit commentary (replace "
        "5 with the actual count and give a nonempty detail): "
        f"{json.dumps(HISTORY_AVAILABILITY_PROMPT_EXAMPLE)}\n"
        "  This model-authored commentary never authorizes an exception: a "
        "reviewed docket entry in the sealed checkout must independently list "
        "the exact target period, available count, and canonical periods.\n"
        "- sourceContext must contain at least 2 source URLs actually used.\n"
        "- sourceContext, reasoning, drivers, and tool calls must not cite or "
        "use private meeting notes, call transcripts, email/chat content, "
        "pasted attachments, personal notes, or non-public local files.\n"
        "- reasoning must contain at least 7 steps, at least 3 tool steps "
        "whose result strings include fetched numbers, one explicit base-rate "
        'or reference-class step (literally say "base rate" or "reference '
        'class"), one math step, one counter-consideration that states what '
        'would land outside the 80% interval (literally use "upside risk", '
        '"downside risk", or "outside the interval"), '
        "one step beginning Prior/update/interval:, and a final forecast step "
        "whose numbers exactly match the cell.\n"
        "- Every tool step result must include at least one fetched numeric "
        "value — an actual statistic from the source, not just field names "
        "or identifiers. Definitional lookups (data dictionaries, field "
        "definitions, methodology pages) belong in text steps, as do other "
        "qualitative source notes. Numbers may come from official public "
        "sources or inspected local run/model artifacts, but the provenance "
        "must be clear.\n"
        f"{resolution_date_rule}"
        "- Do not use existing local catalog point estimates or intervals as "
        "forecast evidence. If inspected, treat them only as non-authoritative "
        "prior strategy context and keep them out of tool-result evidence.\n"
        "- runAt must be the actual UTC date command output from this run.\n"
        "- Slug should be stable and descriptive; if the same target already "
        "exists, reuse the obvious canonical slug rather than inventing a "
        "near-duplicate.\n\n"
        "Emit the final JSON object only. "
        f"(agent {meta['agent']} v{meta['agentVersion']}, "
        f"prompt {meta['promptHash'][:12]}, "
        f"tools {meta['toolPolicyHash'][:12]}, promptMode {mode_label})\n"
    )


def build_ladder_prompt(
    series: str,
    period: str,
    conditional: str | None,
    meta: dict[str, Any],
    target_context: dict[str, Any] | None = None,
    ticket: dict[str, str] | None = None,
) -> str:
    """Fast prompt plus threshold-ladder elicitation.

    The distribution is elicited as a ladder of binary exceedance questions
    (the protocol forecasting-tuned models are trained on — Turtel et al.
    2025, arXiv:2505.17989) and the published point/interval are DERIVED
    from the ladder, instead of stating an interval directly. Everything
    else — research discipline, sigma disclosure, risk steps — is the same
    contract as fast mode.
    """
    base = build_fast_prompt(
        series,
        period,
        conditional,
        meta,
        target_context,
        ticket,
        include_conditional_policy_chain=False,
    )
    ladder_schema = {
        "thresholds": ["strictly increasing numeric rungs"],
        "cumulativeProbabilities": ["non-decreasing, within [0.01, 0.99]"],
    }
    return base + (
        "\n# Threshold-ladder elicitation (promptMode ladder)\n"
        "This run elicits the distribution as binary exceedance questions "
        "BEFORE stating any point estimate, then derives the published "
        "numbers from the ladder.\n"
        "- After research, choose 11-15 strictly increasing thresholds t in "
        "the target's print units spanning your genuine uncertainty: the "
        "first rung's cumulative probability must be <= 0.10 and the last "
        ">= 0.90.\n"
        "- For each rung independently answer the binary question 'What is "
        "the probability the first print is <= t?', as if pricing a binary "
        "market. Probabilities must be non-decreasing across rungs and "
        "within [0.01, 0.99].\n"
        "- Add one math reasoning step that begins 'Ladder:' and lists "
        "every rung literally as 'P(X <= t) = p' pairs.\n"
        "- Derive the published numbers FROM the ladder by linear "
        "interpolation between rungs: pointEstimate at cumulative 0.50, "
        "ciLow at 0.10, ciHigh at 0.90, each rounded to the print "
        "precision. The cell fields and the final forecast step must equal "
        "these derived values exactly.\n"
        "- Keep every fast-mode requirement above (sigma arithmetic, base "
        "rate, upside/downside/outside-the-interval risks). In the "
        "Prior/update/interval step, also state how the ladder-implied 80% "
        "width compares to the 1.28*sigma width.\n"
        "- Add this top-level field to the cell JSON, with your actual "
        "rungs as two equal-length numeric arrays:\n"
        f"{json.dumps({'thresholdLadder': ladder_schema}, indent=2)}\n"
    )


def build_ladder_v2_prompt(
    series: str,
    period: str,
    conditional: str | None,
    meta: dict[str, Any],
    target_context: dict[str, Any] | None = None,
    ticket: dict[str, str] | None = None,
) -> str:
    """Ladder elicitation with a quantile-native derivation contract.

    Pre-registered variant of ladder mode (2026-07-10): the 2026-07-10 model
    wave showed gpt-5.6-luna/-terra reliably producing complete
    quantile-inversion derivations while skipping ladder mode's parametric
    sigma cross-check (0/12 ladder compliance vs gpt-5.5's 6/6). ladder_v2
    keeps the identical ladder elicitation, research discipline, and
    structural gates, but the machine-checkable width derivation is the
    ladder itself — the interpolated 10th/50th/90th percentiles stated
    literally — with no "sigma = X" or 1.28 disclosure demanded. Comparing
    the same models across ladder and ladder_v2 separates capability from
    idiom compliance.
    """
    base = build_fast_prompt(
        series,
        period,
        conditional,
        meta,
        target_context,
        ticket,
        width_discipline="ladder_quantiles",
        mode_label="ladder_v2",
        include_conditional_policy_chain=False,
    )
    ladder_schema = {
        "thresholds": ["strictly increasing numeric rungs"],
        "cumulativeProbabilities": ["non-decreasing, within [0.01, 0.99]"],
    }
    return base + (
        "\n# Threshold-ladder elicitation (promptMode ladder_v2)\n"
        "This run elicits the distribution as binary exceedance questions "
        "BEFORE stating any point estimate, then derives the published "
        "numbers from the ladder.\n"
        "- After research, choose 11-15 strictly increasing thresholds t in "
        "the target's print units spanning your genuine uncertainty: the "
        "first rung's cumulative probability must be <= 0.10 and the last "
        ">= 0.90.\n"
        "- For each rung independently answer the binary question 'What is "
        "the probability the first print is <= t?', as if pricing a binary "
        "market. Probabilities must be non-decreasing across rungs and "
        "within [0.01, 0.99].\n"
        "- Add one math reasoning step that begins 'Ladder:' and lists "
        "every rung literally as 'P(X <= t) = p' pairs, then states the "
        "interpolated '10th percentile at X', 'median at Y', and '90th "
        "percentile at Z' in the same step.\n"
        "- Derive the published numbers FROM the ladder by linear "
        "interpolation between rungs: pointEstimate at cumulative 0.50, "
        "ciLow at 0.10, ciHigh at 0.90, each rounded to the print "
        "precision. The cell fields and the final forecast step must equal "
        "these derived values exactly.\n"
        "- Keep every other requirement above (base rate, "
        "upside/downside/outside-the-interval risks, "
        "Prior/update/interval step).\n"
        "- Add this top-level field to the cell JSON, with your actual "
        "rungs as two equal-length numeric arrays:\n"
        f"{json.dumps({'thresholdLadder': ladder_schema}, indent=2)}\n"
    )


def ladder_interpolate(
    thresholds: list[float], probs: list[float], q: float
) -> float | None:
    """Linear interpolation of the quantile at cumulative probability q."""
    if not thresholds or probs[0] > q or probs[-1] < q:
        return None
    for index in range(1, len(probs)):
        if probs[index] >= q:
            p0, p1 = probs[index - 1], probs[index]
            t0, t1 = thresholds[index - 1], thresholds[index]
            if p1 == p0:
                return t1
            return t0 + (t1 - t0) * (q - p0) / (p1 - p0)
    return thresholds[-1]


def decimal_places(value: Any) -> int:
    text = repr(float(value))
    if "e" in text or "E" in text:
        return 6
    if "." not in text:
        return 0
    return min(len(text.split(".")[1].rstrip("0")), 6)


def ladder_validation_errors(cell: dict[str, Any]) -> list[str]:
    ladder = cell.get("thresholdLadder")
    if not isinstance(ladder, dict):
        return ["ladder run must include a thresholdLadder object"]
    thresholds = ladder.get("thresholds")
    probs = ladder.get("cumulativeProbabilities")
    if not isinstance(thresholds, list) or not isinstance(probs, list):
        return [
            "thresholdLadder must contain thresholds and cumulativeProbabilities arrays"
        ]
    errors: list[str] = []
    if len(thresholds) != len(probs):
        return ["thresholdLadder arrays must have equal length"]
    if not (9 <= len(thresholds) <= 21):
        errors.append(f"thresholdLadder has {len(thresholds)} rungs; want 11-15")
    try:
        thresholds = [float(value) for value in thresholds]
        probs = [float(value) for value in probs]
    except (TypeError, ValueError):
        return ["thresholdLadder arrays must be numeric"]
    if any(b <= a for a, b in zip(thresholds, thresholds[1:])):
        errors.append("thresholds must be strictly increasing")
    if any(b < a for a, b in zip(probs, probs[1:])):
        errors.append("cumulativeProbabilities must be non-decreasing")
    if probs and (probs[0] < 0.005 or probs[-1] > 0.995):
        errors.append("cumulative probabilities must stay within [0.01, 0.99]")
    if probs and probs[0] > 0.12:
        errors.append(f"first rung cumulative probability {probs[0]} must be <= 0.10")
    if probs and probs[-1] < 0.88:
        errors.append(f"last rung cumulative probability {probs[-1]} must be >= 0.90")
    if errors:
        return errors
    # The published numbers must be the ladder's own quantiles (to print
    # precision) — the ladder is the forecast, not decoration around one.
    point = cell.get("pointEstimate")
    ci_low = cell.get("ciLow")
    ci_high = cell.get("ciHigh")
    if not all(isinstance(v, (int, float)) for v in (point, ci_low, ci_high)):
        return ["cell is missing numeric pointEstimate/ciLow/ciHigh"]
    step = 10 ** -max(
        decimal_places(point), decimal_places(ci_low), decimal_places(ci_high)
    )
    tolerance = max(0.075 * (float(ci_high) - float(ci_low)), 0.51 * step)
    for label, stated, q in (
        ("ciLow", float(ci_low), 0.10),
        ("pointEstimate", float(point), 0.50),
        ("ciHigh", float(ci_high), 0.90),
    ):
        derived = ladder_interpolate(thresholds, probs, q)
        if derived is None:
            errors.append(f"ladder does not span cumulative {q} for {label}")
        elif abs(derived - stated) > tolerance:
            errors.append(
                f"{label} {stated} deviates from ladder-derived "
                f"q{int(q * 100)} {round(derived, 6)} beyond tolerance "
                f"{round(tolerance, 6)}"
            )
    return errors


def fast_domain_notes(series: str) -> list[str]:
    if series.startswith("boe."):
        return [
            "Use Bank of England MPC pages and monetary-policy summaries.",
            "Target is usually Bank Rate after the named MPC announcement.",
            "Resolution source should be the Bank of England announcement page.",
        ]
    if series.startswith("ons."):
        return [
            "Use ONS time-series pages, ONS API, and ONS release calendar.",
            "UK CPI/CPIH prints to one decimal; labour-market rates print to "
            "one decimal.",
            "Resolution source should be the relevant ONS release or time-series page.",
        ]
    if series.startswith("statcan."):
        return [
            "Use Statistics Canada The Daily and release schedule.",
            "Canada CPI annual rates print to one decimal.",
            "Resolution source should be the Statistics Canada release/table.",
        ]
    if series.startswith("estat."):
        return [
            "Use Statistics Bureau of Japan/e-Stat CPI pages and release schedule.",
            "Japan CPI annual rates print to one decimal.",
            "Resolution source should be the official CPI release/table.",
        ]
    if series.startswith("eurostat."):
        return [
            "Use Eurostat euro-indicators release calendar and official HICP/IP pages.",
            "Euro-area HICP rates print to one decimal.",
            "Resolution source should be the Eurostat release/data page.",
        ]
    if series.startswith("abs."):
        return [
            "Use ABS release calendar and official monthly CPI indicator pages.",
            "Australia CPI indicator rates print to one decimal.",
            "Resolution source should be the ABS release page.",
        ]
    if series.startswith("census."):
        return [
            "Use Census income, poverty, SPM, and health-insurance release "
            "pages, CPS ASEC historical tables, and the Census release calendar.",
            "For official-poverty targets, distinguish the official poverty "
            "measure from SPM and cite the exact Census table or report.",
            "For SPM targets, name the population group, calendar year, and "
            "whether taxes, credits, transfers, medical expenses, or housing "
            "adjustments matter for the forecast.",
            "For ACS table targets, fetch each history year's values from "
            "the keyless JSON endpoint https://data.census.gov/api/access/"
            "data/table?id=<PRODUCT><YEAR>.<TABLE>&g=010XX00US (for example "
            "ACSDT1Y2024.B28005) and read the cited variable columns from "
            "the returned JSON.",
            "api.census.gov requires an API key (keyless requests redirect "
            "to missing_key.html); never rely on it in keyless runs, and "
            "never present remembered values as fetched ones.",
            "ACS vintage discipline: never mix 5-year estimates into a "
            "1-year series — the 5-year file is a five-year average, so "
            "its level trails the 1-year series; the product id in the "
            "fetch URL (ACSDT1Y vs ACSDT5Y) is the vintage authority.",
        ]
    if series.startswith(("bls.", "bea.", "census.", "dol.", "fed.", "us.")):
        return [
            "Use the official agency release calendar, not inferred cadence.",
            "FRED may be used as a history mirror, but resolution cites the agency.",
            "For FOMC targets, resolve to the target range upper bound after "
            "the announcement.",
            "For DOL claims, name the week-ending date and cite the release date.",
        ]
    if series.startswith("cms."):
        return [
            "Use Medicaid.gov enrollment and eligibility-report pages plus "
            "data.medicaid.gov datasets.",
            "For fixed-vintage Medicaid/CHIP targets, name the reporting "
            "period, preliminary/updated status, and whether the target is a "
            "national total, weighted average, or state row.",
            "If the catalog unit is millions, convert official person counts "
            "to millions in the emitted cell.",
        ]
    if series.startswith(("fns.", "usda.fns.")):
        return [
            "Use USDA FNS program-data pages, official data tables, and the "
            "FNS data release calendar.",
            "For SNAP, WIC, and QC targets, distinguish annual fiscal-year "
            "quality-control releases from monthly participation tables.",
            "If the catalog unit is millions, convert official person counts "
            "to millions in the emitted cell.",
        ]
    if series.startswith("treasury."):
        return [
            "Use U.S. Treasury Monthly Treasury Statement pages, fiscal-year "
            "tables, and official release schedules.",
            "For MTS targets, distinguish monthly amounts, fiscal-year-to-date "
            "amounts, receipts, outlays, refunds, and deficit concepts.",
            "Match the catalog unit, usually billions of nominal dollars.",
        ]
    if series.startswith("irs."):
        return [
            "Use IRS filing-season statistics, annual inflation-adjustment "
            "revenue procedures, and official IRS release pages.",
            "For threshold targets, resolve to the first official IRS value "
            "for the named tax year and parameter, not an inferred estimate "
            "once the official figure is available.",
            "Match the catalog unit, usually nominal dollars or billions of "
            "nominal dollars.",
        ]
    return [
        "Use the official agency data page and release calendar.",
        "FRED or sanctioned mirrors may be used only for history, not final "
        "resolution.",
        "Match the agency's published rounding precision.",
    ]


def default_out_dir(series: str, period: str, run_at: str) -> pathlib.Path:
    date = run_at[:10]
    stamp = slugify(run_at.replace(":", "-"))
    return DEFAULT_RECORD_ROOT / date / f"{stamp}-{slugify(series)}-{slugify(period)}"


# --- Credential hygiene -----------------------------------------------------
# Incident 2026-07-21: during an aging-wave batch, the codex agent ran
# `env | rg -i 'CENSUS|API|KEY'` while hunting for a Census API key, and 18
# credential env vars inherited from the interactive shell landed verbatim in
# recorded trace files; GitHub push protection was the only thing that kept
# them out of the public repo. Two independent layers now guard records/:
#
# 1. Recorded agent subprocesses run under a minimal explicit environment
#    (an allowlist, never a denylist), so an env dump has nothing secret to
#    print. Codex authenticates through CODEX_HOME/auth.json, not env vars.
# 2. Every captured agent stream is redacted before any artifact is written,
#    so a secret read from disk or echoed by a tool still never reaches
#    records/ — and custody roots seal the already-clean bytes, so no
#    post-hoc scrub can break attestation.

AGENT_ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "TERM",
    "SHELL",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    # Non-secret directory path selecting which codex auth/config dir to use.
    "CODEX_HOME",
)


def agent_subprocess_env(
    overrides: dict[str, str] | None = None,
) -> dict[str, str]:
    """Minimal explicit environment for recorded agent subprocesses."""
    env = {
        name: os.environ[name] for name in AGENT_ENV_ALLOWLIST if os.environ.get(name)
    }
    if overrides:
        env.update(overrides)
    return env


def redact_stream_line(line: str) -> str:
    stripped = line.strip()
    if not stripped:
        return line
    # Agent output: an integer past Python's digit limit is a plain
    # ValueError, and nesting past the decoder's stack a RecursionError.
    # Either, from the decoder or from redacting a deep line value-wise,
    # leaves a line the runner cannot redact value-wise, so it gets
    # plain-text redaction. A Codex event stream does not come here:
    # redact_codex_stream holds each of its lines to what it was.
    try:
        payload = json.loads(stripped)
        redacted = redact_json_value(payload)
        return line if redacted == payload else json.dumps(redacted)
    except (ValueError, RecursionError):
        return redact_text(line)


def redact_stream_text(text: str) -> str:
    """Redact a line-oriented agent stream without breaking its structure.

    JSONL event lines are redacted value-wise so they stay parseable;
    non-JSON lines get plain-text redaction. Clean content passes through
    byte-identical.
    """
    if not text:
        return text
    return "\n".join(redact_stream_line(line) for line in text.split("\n"))


def redact_codex_stream(text: str, stream: str) -> str:
    """redact_stream_text for a Codex event stream, refusing to drop an event.

    parse_codex_jsonl keeps a line as an event when it decodes to an object
    and as diagnostic text when it is a JSON syntax error. So redaction must not
    change which a line is. A line whose decoder raises something else (an
    integer past the digit limit, which Codex copies verbatim from
    model-written tool arguments, or nesting past the stack) is an event the
    runner cannot read. A decoded line is redacted value-wise; if that gives
    out (redact_json_value, the compare or json.dumps raising), plain-text
    redaction cannot stand in, since it misses a secret behind a JSON escape.
    A line that is a syntax error must still be one once redacted. Any other
    line raises ValueError, naming the line but not its content, and the
    stage fails.
    """
    if not text:
        return text
    lines = text.split("\n")
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        where = f"Codex {stream} line {index + 1}"
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError:
            redacted = redact_text(line)
            try:
                json.loads(redacted.strip())
            except json.JSONDecodeError:
                lines[index] = redacted
                continue
            except (ValueError, RecursionError):
                pass
            raise ValueError(f"{where} is text redaction would not keep as text")
        except (ValueError, RecursionError) as exc:
            raise ValueError(
                f"{where} is JSON Python cannot decode ({type(exc).__name__})"
            ) from exc
        try:
            value = redact_json_value(payload)
            if value != payload:
                lines[index] = json.dumps(value)
        except (ValueError, RecursionError) as exc:
            raise ValueError(
                f"{where} is an event redaction cannot keep as JSON"
            ) from exc
    return "\n".join(lines)


def redact_response_text(text: str) -> str:
    """Redact an agent response document.

    A whole-document JSON response (the usual final-message shape) is
    redacted value-wise so it stays parseable even when pretty-printed;
    anything else falls back to line-oriented stream redaction.
    """
    if not text:
        return text
    try:
        payload = json.loads(text)
        redacted = redact_json_value(payload)
        return text if redacted == payload else json.dumps(redacted, indent=2)
    except (ValueError, RecursionError):
        return redact_stream_text(text)


def run_agent_command(
    command: str,
    prompt: str,
    prompt_path: pathlib.Path,
    timeout_seconds: int,
) -> dict:
    rendered = command.format(prompt_path=str(prompt_path), repo_root=str(ROOT))
    argv = shlex.split(rendered)
    if not argv:
        raise SystemExit("--command resolved to an empty command")
    started_at = utc_now()
    try:
        completed = subprocess.run(
            argv,
            input=prompt,
            capture_output=True,
            text=True,
            # Agent output: a byte that is not UTF-8 is replaced, as on the
            # timeout path below, rather than raised past every failure path.
            errors="replace",
            check=False,
            timeout=timeout_seconds,
            env=agent_subprocess_env(),
        )
        finished_at = utc_now()
        return {
            "backend": "external_command",
            "argv": argv,
            "startedAt": started_at,
            "finishedAt": finished_at,
            "returnCode": completed.returncode,
            "timedOut": False,
            "stdout": redact_stream_text(completed.stdout),
            "stderr": redact_stream_text(completed.stderr),
        }
    except subprocess.TimeoutExpired as exc:
        finished_at = utc_now()
        stdout = exc.stdout or ""
        stderr = exc.stderr or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode(errors="replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace")
        stdout = redact_stream_text(stdout)
        stderr = redact_stream_text(stderr)
        stderr = (
            f"{stderr}\nagent command timed out after {timeout_seconds} seconds\n"
        ).lstrip()
        return {
            "backend": "external_command",
            "argv": argv,
            "startedAt": started_at,
            "finishedAt": finished_at,
            "returnCode": 124,
            "timedOut": True,
            "stdout": stdout,
            "stderr": stderr,
        }
    except OSError as exc:
        finished_at = utc_now()
        return {
            "backend": "external_command",
            "argv": argv,
            "startedAt": started_at,
            "finishedAt": finished_at,
            "returnCode": 127,
            "timedOut": False,
            "stdout": "",
            "stderr": f"agent command could not start: {exc}\n",
        }


def resolve_codex_cli() -> str:
    """Return the Codex executable, preferring the Desktop-bundled CLI."""
    override = os.getenv("THESIS_CODEX_BIN")
    if override:
        return override

    app_binary = pathlib.Path("/Applications/Codex.app/Contents/Resources/codex")
    if app_binary.exists():
        return str(app_binary)

    return shutil.which("codex") or "codex"


def prepare_codex_home(codex_home: pathlib.Path) -> pathlib.Path:
    """Create a minimal CODEX_HOME that reuses subscription auth, not config."""
    codex_home.mkdir(parents=True, exist_ok=True)
    (codex_home / "skills").mkdir(exist_ok=True)
    source_home = pathlib.Path(
        os.environ.get("CODEX_HOME") or pathlib.Path.home() / ".codex"
    )
    for filename in ("auth.json", "installation_id"):
        source = source_home / filename
        target = codex_home / filename
        if target.exists() or target.is_symlink() or not source.exists():
            continue
        try:
            target.symlink_to(source)
        except OSError:
            shutil.copy2(source, target)
    return codex_home


def positive_int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _poll_plain_file(path: pathlib.Path) -> tuple[str, os.stat_result] | None:
    """The text of path and its stat while a stage runs, if it is a plain file.

    The stage can put anything at path. A FIFO there would block a plain
    read until a writer opened it, and a huge or growing file would hold
    the read, past both timeouts and the guard. So the read opens without
    blocking or following a link, takes only a regular file, and stops at
    RUN_DIR_READ_LIMIT; anything else reads as no output yet.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > RUN_DIR_READ_LIMIT:
            return None
        chunks = []
        remaining = RUN_DIR_READ_LIMIT + 1
        while remaining > 0:
            chunk = os.read(fd, min(1 << 20, remaining))
            if not chunk:
                return b"".join(chunks).decode(errors="replace"), info
            chunks.append(chunk)
            remaining -= len(chunk)
        return None
    except OSError:
        return None
    finally:
        os.close(fd)


def wait_for_codex_process(
    process: subprocess.Popen[str],
    last_message_file: pathlib.Path,
    timeout_seconds: int,
    *,
    heartbeat_paths: list[pathlib.Path],
    settle_seconds: float = 5.0,
    max_output_wait_seconds: float = 30.0,
    max_idle_seconds: float = 120.0,
    poll_interval: float = 0.5,
) -> bool:
    """Wait for Codex, terminating once the last assistant message is stable."""
    start = time.time()
    last_snapshot: tuple[int, int] | None = None
    stable_since: float | None = None
    output_seen_at: float | None = None
    last_activity_at = start
    heartbeat_snapshot: tuple[tuple[int, int, int], ...] | None = None

    def snapshot_activity() -> tuple[tuple[int, int, int], ...]:
        snapshot: list[tuple[int, int, int]] = []
        for path in [last_message_file, *heartbeat_paths]:
            if not path.exists():
                snapshot.append((0, 0, 0))
                continue
            try:
                stat = path.stat()
            except OSError:
                snapshot.append((0, 0, 0))
                continue
            snapshot.append((1, stat.st_size, stat.st_mtime_ns))
        return tuple(snapshot)

    while True:
        if process.poll() is not None:
            return False

        now = time.time()
        if now - start > timeout_seconds:
            raise subprocess.TimeoutExpired(process.args, timeout_seconds)

        current_heartbeat = snapshot_activity()
        if current_heartbeat != heartbeat_snapshot:
            heartbeat_snapshot = current_heartbeat
            last_activity_at = now
        elif now - last_activity_at >= max_idle_seconds:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            raise subprocess.TimeoutExpired(process.args, max_idle_seconds)

        polled = _poll_plain_file(last_message_file)
        if polled is not None:
            text, polled_stat = polled[0].strip(), polled[1]

            if text:
                output_seen_at = output_seen_at or now
                snapshot = (polled_stat.st_size, polled_stat.st_mtime_ns)
                if snapshot == last_snapshot:
                    stable_since = stable_since or now
                    if now - stable_since >= settle_seconds:
                        process.terminate()
                        try:
                            process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait()
                        return True
                else:
                    last_snapshot = snapshot
                    stable_since = None

                if now - output_seen_at >= max_output_wait_seconds:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                    return True

        time.sleep(poll_interval)


def parse_codex_jsonl(stdout_text: str, stderr_text: str) -> dict[str, Any]:
    events: list[dict[str, Any]] = []
    assistant_messages: list[str] = []
    usage_payload: dict[str, Any] | None = None
    last_error: str | None = None
    non_json_lines: list[str] = []

    for stream_name, text in (("stdout", stdout_text), ("stderr", stderr_text)):
        # Newline-only splitting: str.splitlines() also breaks on U+0085,
        # U+2028, U+2029 and ASCII separators that JSON leaves unescaped
        # inside strings, which turned one MCP completion event into
        # non-JSON fragments and dropped it from the archived event stream
        # (see verify_custody._tool_evidence_events).
        for line in text.split("\n"):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                payload = json.loads(stripped)
            except json.JSONDecodeError:
                non_json_lines.append(f"{stream_name}: {line}")
                continue
            if not isinstance(payload, dict):
                continue
            events.append(payload)
            if payload.get("type") == "item.completed":
                item = payload.get("item") or {}
                if item.get("type") == "agent_message" and item.get("text"):
                    assistant_messages.append(str(item["text"]))
            elif payload.get("type") == "turn.completed":
                usage_payload = payload.get("usage") or {}
            elif payload.get("type") == "error":
                last_error = payload.get("message") or "codex exec error"

    events_jsonl = "\n".join(json.dumps(event) for event in events)
    if events_jsonl:
        events_jsonl += "\n"
    return {
        "events": events,
        "eventsJsonl": events_jsonl,
        "assistantText": "\n".join(assistant_messages).strip(),
        "lastAssistantText": (
            assistant_messages[-1].strip() if assistant_messages else ""
        ),
        "usage": usage_payload,
        "lastError": last_error,
        "nonJsonStderr": "\n".join(non_json_lines),
    }


def tool_evidence_mcp_config(
    output_path: pathlib.PurePath,
    *,
    checkout_root: pathlib.PurePath = ROOT,
    python_executable: str = sys.executable,
    allow_fetch: bool = True,
) -> list[str]:
    """Configure only the trusted recorder; signing keys never enter this stage."""
    server = f"mcp_servers.{TOOL_EVIDENCE_MCP_SERVER}"
    names = list(TOOL_EVIDENCE_MCP_TOOLS)
    args = [
        str(checkout_root / "scripts/tool_evidence_mcp.py"),
        "--output",
        str(output_path),
    ]
    if not allow_fetch:
        args.append("--no-fetch")
        names.remove("fetch_source")
    return [
        f"{server}.command=" + json.dumps(python_executable),
        f"{server}.args=" + json.dumps(args, separators=(",", ":")),
        f"{server}.cwd=" + json.dumps(str(checkout_root)),
        f"{server}.required=true",
        f"{server}.enabled_tools=" + json.dumps(names, separators=(",", ":")),
        f"{server}.startup_timeout_sec={TOOL_EVIDENCE_MCP_STARTUP_TIMEOUT_SECONDS}",
        f"{server}.tool_timeout_sec={TOOL_EVIDENCE_MCP_TOOL_TIMEOUT_SECONDS}",
        *[f'{server}.tools.{name}.approval_mode="approve"' for name in names],
    ]


def announcement_mcp_config(
    announcement_url: str,
    *,
    checkout_root: pathlib.PurePath = ROOT,
    python_executable: str = sys.executable,
) -> list[str]:
    """Return the exact trusted MCP overrides for one bounded target URL."""

    server = f"mcp_servers.{ANNOUNCEMENT_MCP_SERVER}"
    script_path = checkout_root / "scripts" / ANNOUNCEMENT_MCP_SCRIPT.name
    return [
        f"{server}.command=" + json.dumps(python_executable),
        f"{server}.args="
        + json.dumps(
            [str(script_path), "--allowed-url", announcement_url],
            separators=(",", ":"),
        ),
        f"{server}.cwd=" + json.dumps(str(checkout_root)),
        f"{server}.required=true",
        f'{server}.enabled_tools=["{ANNOUNCEMENT_MCP_TOOL}"]',
        f"{server}.startup_timeout_sec={ANNOUNCEMENT_MCP_STARTUP_TIMEOUT_SECONDS}",
        f"{server}.tool_timeout_sec={ANNOUNCEMENT_MCP_TOOL_TIMEOUT_SECONDS}",
        f'{server}.tools.{ANNOUNCEMENT_MCP_TOOL}.approval_mode="approve"',
    ]


def target_announcement_url(
    target_context: dict[str, Any] | None,
) -> str | None:
    if not isinstance(target_context, dict) or (
        target_context.get("resolutionDateBasis", "release-calendar")
        != "resolve-by-bound"
    ):
        return None
    binding = target_context.get("sourceBinding")
    url = binding.get("sourceUrl") if isinstance(binding, dict) else None
    return url if isinstance(url, str) and url else None


def enforce_ticket_codex_stream_binding(
    command_result: dict[str, Any],
) -> dict[str, Any]:
    """Fail a ticket stage when raw JSONL and the Codex -o file disagree."""

    if (
        command_result.get("backend") != "codex"
        or command_result.get("returnCode") != 0
    ):
        return command_result
    raw_stdout = command_result.get("codexStdoutRaw")
    raw_stderr = command_result.get("codexStderrRaw")
    last_message = command_result.get("codexLastMessage")
    mismatch = not all(
        isinstance(value, str) for value in (raw_stdout, raw_stderr, last_message)
    )
    if not mismatch:
        try:
            replayed = parse_codex_jsonl(raw_stdout, raw_stderr)
        except Exception:
            mismatch = True
        else:
            mismatch = replayed["lastAssistantText"] != last_message
    if not mismatch:
        return command_result

    message = (
        "ticket mode refused successful Codex stage because raw JSONL and the "
        "codex_last_message artifact disagree"
    )
    failed = copy.deepcopy(command_result)
    failed["returnCode"] = 1
    prior_stderr = str(failed.get("stderr") or "").rstrip()
    failed["stderr"] = f"{prior_stderr}\n{message}".lstrip()
    trace = failed.get("codexTrace")
    if isinstance(trace, dict):
        trace["effectiveReturnCode"] = 1
        trace["lastError"] = message
    return failed


# --- Workspace-mutation guard -----------------------------------------------
# The read-only Codex sandbox denies all sockets (curl inside it exits 6,
# "could not resolve host"), and the hosted web-search tool cannot fetch raw
# JSON from CDN-fronted agency APIs (data.census.gov returns "Cache miss").
# Network-enabled runs therefore use the workspace-write sandbox with
# `sandbox_workspace_write.network_access=true` — which also makes the
# checkout writable. These guards keep the honesty contract mechanical for
# such runs: fingerprint the run dir and the git tree around the agent
# stage, and fail the run closed on any mutation. Additions inside the run
# dir are additionally caught at promotion by custody inventory v2 (which
# rejects unreferenced files), and mid-run edits to sealed artifacts by the
# manifest/custody hash mismatch; this guard fails at run time instead and
# covers the rest of the worktree, which custody never sees.
#
# The run dir belongs to the runner, so after a stage that broke any of this
# the guard rebuilds it rather than repairing it in place. It moves the
# stage's directory aside as one entry, makes a fresh directory, and writes
# back the runner's own artifacts (bytes and mode) and the stage's last
# message when that is a plain file. Every operation is relative to the run
# dir's parent, which the runner opened before the stage, and refuses to
# follow a link, so a link the stage planted (anywhere below the run dir, or
# in place of it) is never written, removed or chmodded through. The
# moved-aside tree is then removed the same way, and with it anything the
# stage moved into the run dir from elsewhere. When the run dir cannot be
# rebuilt (the path to it changed, an artifact cannot be restored, a write
# fails, or the stage's tree cannot be moved aside or removed), the runner
# writes nothing more and exits without a manifest (UnsafeRunDirError), and
# what the stage left stays on disk (in part, if removing it stopped
# partway). The violations name the paths the guard saw change and quote no
# file's contents; of the stage's files, a rebuild keeps only a plain last
# message. Without the rebuild a failed run's own directory failed custody
# and the publisher's file inventory, and one such run refused the whole
# batch. The rebuild touches nothing outside the run dir's path and the names
# beside it.

# A regular file larger than this is fingerprinted by mode, size and link
# count, not content.
RUN_DIR_READ_LIMIT = 256 * 1024 * 1024
# Directories nested deeper than this are recorded but not descended into.
RUN_DIR_SCAN_DEPTH = 32
_DIR_NOFOLLOW = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class UnsafeRunDirError(RuntimeError):
    """The run dir could not be put back; nothing more may be written to it."""


class RunDirIOError(Exception):
    """The runner's own read or write in the run dir failed.

    The guard fingerprints modes, not macOS file flags or ACLs, and a disk
    can fill, so a run dir can pass the guard and still refuse the runner.
    The run then ends as an unsafe one does: no manifest, exit 1. This is
    deliberately not a RuntimeError, OSError or ValueError, which the
    failure paths record as ordinary run failures; it must reach main().
    """


def write_run_bytes(path: pathlib.Path, data: bytes) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    except OSError as exc:
        raise RunDirIOError(f"write {path.name}: {exc}") from exc


def read_run_bytes(path: pathlib.Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise RunDirIOError(f"read {path.name}: {exc}") from exc


def run_file_ref(
    artifact_type: str, path: pathlib.Path, created_at: str
) -> dict[str, Any]:
    """An artifact ref for a file the runner wrote, from one read of it.

    The size comes from the bytes read, not a stat: a stage can leave an
    inherited ACL that lets the runner read a file but not stat it.
    """
    data = read_run_bytes(path)
    return {
        "artifactType": artifact_type,
        "path": repo_relative(path),
        "sha256": sha256_bytes(data),
        "bytes": len(data),
        "createdAt": created_at,
    }


def _status_line_inside(line: str, run_dir_token: str) -> bool:
    """Whether every path a porcelain v1 line names is the run dir or below it."""
    for raw in line[3:].split(" -> "):
        path = raw
        if len(raw) >= 2 and raw[0] == raw[-1] == '"':
            path = codecs.escape_decode(raw[1:-1].encode())[0].decode(
                "utf-8", "replace"
            )
        if path != run_dir_token and not path.startswith(f"{run_dir_token}/"):
            return False
    return True


def git_porcelain_lines(out_dir: pathlib.Path) -> list[str] | None:
    """Sorted `git status --porcelain` lines for ROOT, minus the run dir."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(ROOT), "status", "--porcelain=v1", "-uall"],
            capture_output=True,
            text=True,
            timeout=120,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    run_dir_token = repo_relative(out_dir)
    lines = []
    for line in proc.stdout.splitlines():
        if run_dir_token and _status_line_inside(line, run_dir_token):
            continue
        lines.append(line)
    return sorted(lines)


# What the guard records for an entry below the run dir, never following a
# link: ("dir", mode); ("file", mode, size, links, bytes), where bytes is
# None when the runner cannot read the file or it exceeds RUN_DIR_READ_LIMIT;
# ("link", target); or ("other", file-type bits, or None if it vanished).
RunDirEntry = tuple[Any, ...]


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _read_regular_at(dir_fd: int, name: str, info: os.stat_result) -> bytes | None:
    try:
        fd = os.open(
            name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            dir_fd=dir_fd,
        )
    except OSError:
        return None
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or _identity(opened) != _identity(info):
            return None
        chunks = []
        remaining = RUN_DIR_READ_LIMIT + 1
        while remaining > 0:
            chunk = os.read(fd, min(1 << 20, remaining))
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)
            remaining -= len(chunk)
        return None
    except OSError:
        return None
    finally:
        os.close(fd)


def _entry_at(
    dir_fd: int, name: str, read: Callable[[os.stat_result], bool] | None = None
) -> tuple[RunDirEntry, os.stat_result | None]:
    """The entry name below dir_fd; read decides whether a file's bytes count."""
    try:
        info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        return ("other", None), None
    mode = stat.S_IMODE(info.st_mode)
    if stat.S_ISDIR(info.st_mode):
        return ("dir", mode), info
    if stat.S_ISLNK(info.st_mode):
        try:
            target: str | None = os.readlink(name, dir_fd=dir_fd)
        except OSError:
            target = None
        return ("link", target), info
    if not stat.S_ISREG(info.st_mode):
        return ("other", stat.S_IFMT(info.st_mode)), info
    content = (
        _read_regular_at(dir_fd, name, info)
        if info.st_size <= RUN_DIR_READ_LIMIT and (read is None or read(info))
        else None
    )
    return ("file", mode, info.st_size, info.st_nlink, content), info


def _open_dir_at(root_fd: int, rel: str) -> int:
    """Open the directory rel below root_fd, refusing a link at every step."""
    fd = os.dup(root_fd)
    try:
        for part in rel.split("/") if rel else []:
            child = os.open(part, _DIR_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


def _scan_run_dir(
    root_fd: int, read: Callable[[str, os.stat_result], bool] | None = None
) -> dict[str, RunDirEntry]:
    """Every entry below the directory open at root_fd.

    A directory the runner cannot open, or one deeper than
    RUN_DIR_SCAN_DEPTH, is an entry whose contents are not listed. read
    decides which files' bytes are read; by default all of them are.
    """
    entries: dict[str, RunDirEntry] = {}
    pending = [""]
    while pending:
        rel_dir = pending.pop()
        try:
            dir_fd = _open_dir_at(root_fd, rel_dir)
        except OSError:
            continue
        try:
            try:
                names = os.listdir(dir_fd)
            except OSError:
                continue
            for name in names:
                rel = f"{rel_dir}/{name}" if rel_dir else name
                entry, _info = _entry_at(
                    dir_fd,
                    name,
                    None if read is None else lambda info, rel=rel: read(rel, info),
                )
                entries[rel] = entry
                if entry[0] == "dir" and rel.count("/") < RUN_DIR_SCAN_DEPTH:
                    pending.append(rel)
        finally:
            os.close(dir_fd)
    return entries


def workspace_guard_snapshot(out_dir: pathlib.Path) -> dict[str, Any]:
    """Fingerprint the run dir before a stage, holding its parent open.

    Pass the result to close_workspace_guard when the stage is done. A run
    dir the guard cannot fingerprint (an earlier stage took read permission
    from its parent, say) is unsafe: the run ends with no record.
    """
    try:
        parent_fd = os.open(out_dir.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError as exc:
        raise UnsafeRunDirError(
            f"run directory could not be fingerprinted before agent stage: {exc}"
        ) from exc
    try:
        entry, info = _entry_at(parent_fd, out_dir.name)
        if info is None or entry[0] != "dir":
            raise UnsafeRunDirError(f"run directory is not a directory: {out_dir}")
        run_fd = os.open(out_dir.name, _DIR_NOFOLLOW, dir_fd=parent_fd)
        try:
            entries = _scan_run_dir(run_fd)
        finally:
            os.close(run_fd)
        parent_id = _identity(os.fstat(parent_fd))
        chain, end = _path_chain(out_dir.parent)
        if end != parent_id:
            raise UnsafeRunDirError(
                "run directory's path does not lead to the directory the guard "
                f"opened: {out_dir}"
            )
        return {
            "parentFd": parent_fd,
            "parentId": parent_id,
            "parentChain": chain,
            "runName": out_dir.name,
            "runId": _identity(info),
            "outDirMode": entry[1],
            "outDirEntries": entries,
            "gitStatus": git_porcelain_lines(out_dir),
        }
    except OSError as exc:
        os.close(parent_fd)
        raise UnsafeRunDirError(
            f"run directory could not be fingerprinted before agent stage: {exc}"
        ) from exc
    except BaseException:
        os.close(parent_fd)
        raise


def close_workspace_guard(pre: dict[str, Any] | None) -> None:
    fd = pre.pop("parentFd", None) if pre is not None else None
    if fd is not None:
        os.close(fd)


# Linux's MAXSYMLINKS; macOS stops at 32, so the kernel refuses any path this
# allows past it before the walk would.
_PATH_LINK_LIMIT = 40


def _path_chain(path: pathlib.Path) -> tuple[list[tuple[Any, ...]], tuple[int, int]]:
    """Every entry the kernel passes through to reach path, and where it ends.

    The walk looks each component up as the kernel does: it lstats the
    entry, splices in a link's target (from the root if absolute), and takes
    ".." from the directory reached so far, never from the text. So a link
    followed by ".." (where os.path.abspath would collapse the pair) leads
    where open() leads. A relative path starts at the working directory.
    Each entry is (name, device, inode, file type, link target or None),
    and the second value is the identity of the directory the walk ends in.

    A link that was there before the stage (macOS /tmp, say) stays in the
    chain with every entry it leads through. A stage that renames, replaces
    or re-points any entry on the way, even with a link back to the same
    directory, changes the chain.
    """
    text = os.fspath(path)
    if not text.startswith("/"):
        text = os.path.join(os.getcwd(), text)
    pending = text.split("/")[::-1]
    at: list[str] = []
    root = os.lstat("/")
    ids = [_identity(root)]
    chain: list[tuple[Any, ...]] = [
        ("/", *_identity(root), stat.S_IFMT(root.st_mode), None)
    ]
    links = 0
    while pending:
        part = pending.pop()
        if part in ("", "."):
            continue
        if part == "..":
            if at:
                at.pop()
                ids.pop()
            continue
        here = "/" + "/".join([*at, part])
        info = os.lstat(here)
        kind = stat.S_IFMT(info.st_mode)
        if stat.S_ISLNK(info.st_mode):
            links += 1
            if links > _PATH_LINK_LIMIT:
                raise OSError(errno.ELOOP, "too many levels of symbolic links", text)
            target = os.readlink(here)
            chain.append((part, *_identity(info), kind, target))
            if target.startswith("/"):
                at = []
                ids = ids[:1]
            pending.extend(target.split("/")[::-1])
            continue
        chain.append((part, *_identity(info), kind, None))
        at.append(part)
        ids.append(_identity(info))
    return chain, ids[-1]


def _parent_unchanged(pre: dict[str, Any], out_dir: pathlib.Path) -> bool:
    """Whether the run dir's path still leads to the parent the guard holds.

    Every entry the lookup passes through must be the entry it was before
    the stage: a path the stage re-routed through a new link fails even when
    the link leads back to the directory the guard holds.
    """
    try:
        chain, end = _path_chain(out_dir.parent)
        return (
            _identity(os.stat(out_dir.parent)) == pre["parentId"]
            and end == pre["parentId"]
            and chain == pre["parentChain"]
        )
    except OSError:
        return False


def _plain_stage_output(entry: RunDirEntry | None) -> bool:
    """A stage output the runner can read, and rewrite in place, as its own."""
    return (
        entry is not None
        and entry[0] == "file"
        and entry[4] is not None
        and entry[3] == 1
        and entry[1] & 0o600 == 0o600
    )


def workspace_guard_violations(
    pre: dict[str, Any],
    out_dir: pathlib.Path,
    allowed_new: set[str],
) -> list[str]:
    violations = []
    parent_fd = pre["parentFd"]
    if not _parent_unchanged(pre, out_dir):
        violations.append("run directory's path changed during agent stage")
    entry, info = _entry_at(parent_fd, pre["runName"])
    if info is None or entry[0] != "dir" or _identity(info) != pre["runId"]:
        violations.append("run directory replaced or removed during agent stage")
    else:
        if entry[1] != pre["outDirMode"]:
            violations.append("run directory permissions changed during agent stage")
        pre_entries: dict[str, RunDirEntry] = pre["outDirEntries"]

        def worth_reading(rel: str, info: os.stat_result) -> bool:
            # Only bytes that can matter: an artifact the same size as the
            # runner's, or a stage output. A stage cannot make the runner
            # read whatever it leaves elsewhere.
            before = pre_entries.get(rel)
            if before is not None:
                return before[0] == "file" and before[2] == info.st_size
            return rel in allowed_new

        post_entries: dict[str, RunDirEntry] | None = None
        try:
            run_fd = os.open(pre["runName"], _DIR_NOFOLLOW, dir_fd=parent_fd)
        except OSError:
            violations.append("run directory unreadable after agent stage")
        else:
            try:
                post_entries = _scan_run_dir(run_fd, worth_reading)
            finally:
                os.close(run_fd)
        if post_entries is not None:
            for rel, before in pre_entries.items():
                if rel not in post_entries:
                    violations.append(f"run artifact deleted during agent stage: {rel}")
                elif post_entries[rel] != before:
                    violations.append(
                        f"run artifact modified during agent stage: {rel}"
                    )
            for rel, after in post_entries.items():
                if rel in pre_entries:
                    continue
                if rel not in allowed_new:
                    violations.append(
                        f"unexpected file created in run dir during agent stage: {rel}"
                    )
                elif not _plain_stage_output(after):
                    violations.append(
                        "stage output is not a plain readable file after agent "
                        f"stage: {rel}"
                    )
    pre_git = pre["gitStatus"]
    post_git = git_porcelain_lines(out_dir)
    if pre_git is not None and post_git is not None:
        for line in sorted(set(post_git) - set(pre_git)):
            violations.append(
                f"workspace tree changed during agent stage: {line.strip()}"
            )
        for line in sorted(set(pre_git) - set(post_git)):
            violations.append(
                f"workspace tree entry cleared during agent stage: {line.strip()}"
            )
    return violations


def _chmod_dir_at(dir_fd: int, name: str, mode: int) -> None:
    """chmod the directory name below dir_fd without following a link."""
    try:
        os.chmod(name, mode, dir_fd=dir_fd, follow_symlinks=False)
        return
    except (NotImplementedError, ValueError):
        # Linux's fchmodat cannot refuse links on every libc: pin the entry
        # with O_PATH and chmod the inode that descriptor names.
        if not hasattr(os, "O_PATH"):
            raise OSError(errno.ENOTSUP, "chmod without following links", name)
    fd = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
    try:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(errno.ENOTDIR, "not a directory", name)
        os.chmod(f"/proc/self/fd/{fd}", mode)
    finally:
        os.close(fd)


def _remove_tree_at(parent_fd: int, name: str) -> None:
    """Remove name below parent_fd without following a link below it.

    Each directory found is moved up into the top directory before it is
    emptied, so a tree of any depth is removed with two descriptors open.
    """
    info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode):
        os.unlink(name, dir_fd=parent_fd)
        return
    _chmod_dir_at(parent_fd, name, 0o700)
    top = os.open(name, _DIR_NOFOLLOW, dir_fd=parent_fd)
    try:
        pending: list[str | None] = [None]
        while pending:
            sub = pending.pop()
            if sub is None:
                dir_fd = os.dup(top)
            else:
                _chmod_dir_at(top, sub, 0o700)
                dir_fd = os.open(sub, _DIR_NOFOLLOW, dir_fd=top)
            try:
                for child in os.listdir(dir_fd):
                    child_info = os.stat(child, dir_fd=dir_fd, follow_symlinks=False)
                    if not stat.S_ISDIR(child_info.st_mode):
                        os.unlink(child, dir_fd=dir_fd)
                    elif sub is None:
                        pending.append(child)
                    else:
                        # Moving a directory to a new parent needs write
                        # permission on it (Linux updates its "..").
                        _chmod_dir_at(dir_fd, child, 0o700)
                        flat = f".flat-{secrets.token_hex(8)}"
                        os.rename(child, flat, src_dir_fd=dir_fd, dst_dir_fd=top)
                        pending.append(flat)
            finally:
                os.close(dir_fd)
            if sub is not None:
                os.rmdir(sub, dir_fd=top)
    finally:
        os.close(top)
    os.rmdir(name, dir_fd=parent_fd)


def _create_file_at(dir_fd: int, name: str, content: bytes, mode: int) -> None:
    fd = os.open(
        name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
        dir_fd=dir_fd,
    )
    try:
        view = memoryview(content)
        while view:
            view = view[os.write(fd, view) :]
        os.fchmod(fd, mode)
    finally:
        os.close(fd)


def _stage_outputs_at(
    parent_fd: int, aside: str, allowed_new: set[str]
) -> dict[str, bytes]:
    """The plain stage outputs in the moved-aside run dir."""
    _chmod_dir_at(parent_fd, aside, 0o700)
    aside_fd = os.open(aside, _DIR_NOFOLLOW, dir_fd=parent_fd)
    try:
        kept = {}
        for name in sorted(allowed_new):
            entry, _info = _entry_at(aside_fd, name)
            if _plain_stage_output(entry):
                kept[name] = entry[4]
        return kept
    finally:
        os.close(aside_fd)


def _write_run_dir(
    parent_fd: int, name: str, pre: dict[str, Any], kept: dict[str, bytes]
) -> None:
    """Write the snapshot and kept outputs into the empty directory name."""
    entries: dict[str, RunDirEntry] = pre["outDirEntries"]
    run_fd = os.open(name, _DIR_NOFOLLOW, dir_fd=parent_fd)
    try:
        dirs = sorted(
            (rel for rel, entry in entries.items() if entry[0] == "dir"),
            key=lambda rel: rel.count("/"),
        )
        for rel in dirs:
            head, _, leaf = rel.rpartition("/")
            dir_fd = _open_dir_at(run_fd, head)
            try:
                os.mkdir(leaf, 0o700, dir_fd=dir_fd)
            finally:
                os.close(dir_fd)
        files = [
            (rel, entry[4], entry[1])
            for rel, entry in entries.items()
            if entry[0] == "file"
        ]
        files += [(rel, content, 0o644) for rel, content in kept.items()]
        for rel, content, mode in files:
            head, _, leaf = rel.rpartition("/")
            dir_fd = _open_dir_at(run_fd, head)
            try:
                _create_file_at(dir_fd, leaf, content, mode)
            finally:
                os.close(dir_fd)
        for rel in reversed(dirs):
            dir_fd = _open_dir_at(run_fd, rel)
            try:
                os.fchmod(dir_fd, entries[rel][1])
            finally:
                os.close(dir_fd)
        os.fchmod(run_fd, pre["outDirMode"])
    finally:
        os.close(run_fd)


def restore_run_dir(
    pre: dict[str, Any],
    out_dir: pathlib.Path,
    allowed_new: set[str],
) -> None:
    """Rebuild the run dir from the snapshot plus the plain stage outputs.

    The stage's tree is moved aside first. The rebuild is then written under
    a temporary name and renamed into place, so once the stage's tree is
    aside the run dir's path holds either nothing or the whole rebuild (the
    runner's pre-stage artifacts and the stage's plain last message). Raises
    UnsafeRunDirError when it cannot rebuild: the caller must then write
    nothing more into the run dir. Once the rebuild has started, the error
    names what is left; a refusal before it (the path changed, an artifact
    cannot be restored) moves nothing and names nothing the stage left, so
    whatever the stage left stays where it left it.
    """
    parent_fd = pre["parentFd"]
    name = pre["runName"]
    if not _parent_unchanged(pre, out_dir):
        raise UnsafeRunDirError(
            "the path to the run directory changed during the stage"
        )
    for rel, entry in pre["outDirEntries"].items():
        if entry[0] != "dir" and (entry[0] != "file" or entry[4] is None):
            raise UnsafeRunDirError(f"run artifact cannot be restored: {rel}")
    # Each name is no longer than the other: a run dir name that fits beside
    # one fits beside both.
    token = secrets.token_hex(8)
    aside_name = f".{name}.stage-{token}"
    build_name = f".{name}.build-{token}"
    # What the stage left at the run dir's path: "unknown" until a lookup
    # says, then "here", "none", or "moved" once it is aside.
    at_path = "unknown"
    aside: str | None = None
    rebuild: str | None = None
    installed = False
    try:
        try:
            info: os.stat_result | None = os.stat(
                name, dir_fd=parent_fd, follow_symlinks=False
            )
        except FileNotFoundError:
            info = None
            at_path = "none"
        else:
            at_path = "here"
        if info is not None:
            os.rename(name, aside_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            aside = aside_name
            at_path = "moved"
        kept = (
            _stage_outputs_at(parent_fd, aside, allowed_new)
            if aside is not None and info is not None and stat.S_ISDIR(info.st_mode)
            else {}
        )
        os.mkdir(build_name, 0o700, dir_fd=parent_fd)
        rebuild = build_name
        _write_run_dir(parent_fd, rebuild, pre, kept)
        os.rename(rebuild, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        rebuild = None
        installed = True
        if aside is not None:
            _remove_tree_at(parent_fd, aside)
    except Exception as exc:
        # Name what is left beside the run dir: the operator must remove it
        # before anything adds the date folder wholesale.
        left = ""
        if rebuild is not None and not _removed_at(parent_fd, rebuild):
            left += f"; a partial rebuild is left at {out_dir.parent / rebuild}"
        if at_path == "here":
            left += f"; the stage's tree is left in place at {out_dir}"
        elif at_path == "unknown":
            left += (
                "; the run directory could not be looked up, so anything the "
                f"stage left there is still at {out_dir}"
            )
        elif aside is not None and _exists_at(parent_fd, aside):
            left += f"; the stage's tree is left at {out_dir.parent / aside}"
        headline = (
            "run directory rebuilt, but the stage's tree could not be removed"
            if installed
            else "run directory could not be rebuilt"
        )
        detail = (
            str(exc) if isinstance(exc, OSError) else f"{type(exc).__name__}: {exc}"
        )
        raise UnsafeRunDirError(f"{headline}: {detail}{left}") from exc
    except BaseException:
        if rebuild is not None:
            _removed_at(parent_fd, rebuild)
        raise


def _exists_at(dir_fd: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def _removed_at(dir_fd: int, name: str) -> bool:
    """Remove the tree name below dir_fd; whether nothing is left there."""
    try:
        _remove_tree_at(dir_fd, name)
    except OSError:
        return not _exists_at(dir_fd, name)
    return True


def run_codex_agent_command(
    *,
    prompt: str,
    timeout_seconds: int,
    model: str,
    out_dir: pathlib.Path,
    prefix: str,
    search: bool,
    sandbox: str,
    reasoning_effort: str | None,
    network: bool = False,
    announcement_url: str | None = None,
) -> dict[str, Any]:
    """Record controlled tool traffic outside the agent's writable checkout."""
    from tool_evidence import (
        EvidenceError,
        _strict_json,
        bind_native_events,
        empty_evidence,
        native_tool_events,
        verify_evidence,
    )

    # TMPDIR is writable to the stage, which can make the spool undeletable
    # (a macOS ACL denying delete); that must not end the run.
    with tempfile.TemporaryDirectory(
        prefix="thesis-tool-evidence-", ignore_cleanup_errors=True
    ) as spool:
        output = pathlib.Path(spool) / "tool_evidence.json"
        output.write_text(json.dumps(empty_evidence()) + "\n")
        result = _run_codex_agent_command(
            prompt=prompt,
            timeout_seconds=timeout_seconds,
            model=model,
            out_dir=out_dir,
            prefix=prefix,
            search=search,
            sandbox=sandbox,
            reasoning_effort=reasoning_effort,
            network=network,
            announcement_url=announcement_url,
            evidence_output=output,
        )
        try:
            if (
                output.is_symlink()
                or not output.is_file()
                or output.stat().st_size > 64 * 1024 * 1024
            ):
                raise ValueError("missing, unsafe, or oversized capture file")
            raw = output.read_bytes()
            payload = _strict_json(raw)
            if not isinstance(payload, dict):
                raise ValueError("capture must be a JSON object")
            # The custody canonicalizer cannot represent non-finite values.
            canonical_bytes(payload)
        except (OSError, ValueError, TypeError, OverflowError, RecursionError):
            payload = {
                **empty_evidence(),
                "captureError": "Capture file was missing, unsafe, or invalid JSON",
            }
            raw = (json.dumps(payload) + "\n").encode()
        report = {**verify_evidence(payload), "evidenceSha256": sha256_bytes(raw)}
        result["toolEvidence"] = {
            "schemaVersion": "thesis_tool_evidence_v1",
            "artifact": f"{prefix}tool_evidence.json",
            "verificationArtifact": f"{prefix}tool_evidence_verification.json",
        }
        result["toolEvidenceRaw"] = raw
        result["toolEvidenceVerification"] = report
        binding_error: str | None = None
        if report["valid"] and result.get("returnCode") == 0:
            # Bind now, from the exact redacted stream that will be archived,
            # so a stage whose native events do not account for every
            # recorded call fails as one run instead of blocking a whole
            # docket publication. The publisher repeats the same check from
            # the archived file (verify_custody.verify_tool_evidence_stage).
            try:
                bind_native_events(
                    payload,
                    native_tool_events(str(result.get("codexStdoutRaw") or "")),
                )
            except EvidenceError as exc:
                binding_error = str(exc)
        if not report["valid"] or binding_error:
            failure = (
                "Tool evidence verification failed"
                if not report["valid"]
                else f"Tool evidence native binding failed: {binding_error}"
            )
            result["returnCode"] = 1
            result["stderr"] = str(result.get("stderr", "")) + f"\n{failure}."
            # The run records this as a tool_evidence failure, not as cells:
            # a stage whose evidence failed cannot vouch for its output.
            result["toolEvidenceFailure"] = failure
            if isinstance(result.get("codexTrace"), dict):
                result["codexTrace"]["effectiveReturnCode"] = 1
                result["codexTrace"]["lastError"] = failure
        return result


def _run_codex_agent_command(
    *,
    prompt: str,
    timeout_seconds: int,
    model: str,
    out_dir: pathlib.Path,
    prefix: str,
    search: bool,
    sandbox: str,
    reasoning_effort: str | None,
    network: bool = False,
    announcement_url: str | None = None,
    evidence_output: pathlib.Path,
) -> dict[str, Any]:
    """Run a prompt through Codex CLI/ChatGPT auth and retain the full trace."""
    out_dir.mkdir(parents=True, exist_ok=True)
    last_message_file = out_dir / f"{prefix}codex_last_message.txt"
    last_message_file.unlink(missing_ok=True)

    cmd = [resolve_codex_cli()]
    if search:
        cmd.append("--search")
    cmd.extend(
        [
            "exec",
            "--json",
            "--skip-git-repo-check",
            "--ignore-user-config",
            "-o",
            str(last_message_file),
            "-m",
            model,
        ]
    )
    if reasoning_effort:
        cmd.extend(["-c", f'reasoning_effort="{reasoning_effort}"'])
    if network:
        cmd.extend(["-c", "sandbox_workspace_write.network_access=true"])
    for config in tool_evidence_mcp_config(
        evidence_output, allow_fetch=search or network
    ):
        cmd.extend(["-c", config])
    if announcement_url is not None:
        for config in announcement_mcp_config(announcement_url):
            cmd.extend(["-c", config])
    cmd.extend(["-C", str(ROOT), "-s", sandbox, prompt])
    logged_cmd = [*cmd[:-1], "<prompt>"]

    guard_pre = workspace_guard_snapshot(out_dir) if sandbox != "read-only" else None

    started_at = utc_now()
    terminated_after_output = False
    timed_out = False
    timeout_reason: str | None = None
    stdout_text = ""
    stderr_text = ""
    process_return_code = 1
    process: subprocess.Popen[str] | None = None
    run_error: Exception | None = None
    workspace_mutations: list[str] | None = None

    try:
        try:
            codex_home_dir = tempfile.mkdtemp(prefix="thesis-codex-home-")
            try:
                with (
                    tempfile.NamedTemporaryFile(mode="w+", delete=False) as stdout_file,
                    tempfile.NamedTemporaryFile(mode="w+", delete=False) as stderr_file,
                ):
                    codex_home = prepare_codex_home(pathlib.Path(codex_home_dir))
                    codex_env = agent_subprocess_env({"CODEX_HOME": str(codex_home)})
                    stdout_path = pathlib.Path(stdout_file.name)
                    stderr_path = pathlib.Path(stderr_file.name)
                    try:
                        process = subprocess.Popen(
                            cmd,
                            stdin=subprocess.DEVNULL,
                            stdout=stdout_file,
                            stderr=stderr_file,
                            text=True,
                            cwd=ROOT,
                            env=codex_env,
                        )
                        try:
                            terminated_after_output = wait_for_codex_process(
                                process,
                                last_message_file,
                                timeout_seconds,
                                heartbeat_paths=[stdout_path, stderr_path],
                                max_idle_seconds=positive_int_env(
                                    "THESIS_CODEX_IDLE_TIMEOUT_SECONDS",
                                    min(timeout_seconds, 120),
                                ),
                            )
                        except subprocess.TimeoutExpired as exc:
                            timed_out = True
                            timeout_reason = (
                                "idle"
                                if exc.timeout
                                == positive_int_env(
                                    "THESIS_CODEX_IDLE_TIMEOUT_SECONDS",
                                    min(timeout_seconds, 120),
                                )
                                else "wall"
                            )
                            process.kill()
                            process.wait()
                        process_return_code = process.returncode or 0
                    finally:
                        # The guard below must not run beside a live stage.
                        if process is not None and process.poll() is None:
                            process.kill()
                            process.wait()
                        for capture in (stdout_path, stderr_path):
                            try:
                                capture.unlink(missing_ok=True)
                            except OSError:
                                pass
                    # Read the captures through the runner's own handles: the
                    # stage can remove their paths (TMPDIR is writable to it),
                    # and that must not make the runner skip the guard.
                    stdout_file.seek(0)
                    stdout_text = redact_codex_stream(stdout_file.read(), "stdout")
                    stderr_file.seek(0)
                    stderr_text = redact_codex_stream(stderr_file.read(), "stderr")
            finally:
                shutil.rmtree(codex_home_dir, ignore_errors=True)
        except Exception as exc:
            run_error = exc
        if guard_pre is not None and process is not None:
            # Before anything below reads the stage's output or writes an
            # artifact: a link the stage planted under an artifact name must
            # not be read through or written through. restore_run_dir raises
            # UnsafeRunDirError when the run dir cannot be put back, and the run
            # then ends without writing anything more.
            allowed_new = {last_message_file.name}
            try:
                workspace_mutations = workspace_guard_violations(
                    guard_pre, out_dir, allowed_new
                )
            except Exception as exc:
                workspace_mutations = [
                    "run directory could not be checked after agent stage: "
                    f"{type(exc).__name__}"
                ]
            if workspace_mutations:
                restore_run_dir(guard_pre, out_dir, allowed_new)
    finally:
        close_workspace_guard(guard_pre)

    parsed: dict[str, Any] = {}
    if run_error is None:
        # redact_codex_stream has already failed the stage on a line Python
        # cannot decode. What parsing can still raise (re-encoding events
        # nested past the encoder's stack, say) fails it the same way, and
        # the event stream, which custody would decode again, is not kept.
        try:
            parsed = parse_codex_jsonl(stdout_text, stderr_text)
        except (ValueError, RecursionError) as exc:
            run_error = exc

    if run_error is not None:
        finished_at = utc_now()
        # Only a CLI that never started is "not found"; a stage that ran and
        # then failed is an error the guard has already looked at.
        missing = process is None and isinstance(run_error, FileNotFoundError)
        message = (
            "codex CLI not found"
            if missing
            else f"Error running codex CLI: {run_error}"
        )
        return_code = 127 if missing else 1
        # A stage that ran keeps what the runner measured of its process (a
        # timeout, say, before its stream failed to decode); its own exit
        # stays the failure's.
        ran = (
            {}
            if process is None
            else {
                "processReturnCode": process.returncode,
                "timeoutReason": timeout_reason,
                "terminatedAfterOutput": terminated_after_output,
            }
        )
        return {
            "backend": "codex",
            "argv": logged_cmd,
            "networkAccess": network,
            "timeoutSeconds": timeout_seconds,
            **(
                {"workspaceMutations": workspace_mutations}
                if workspace_mutations is not None
                else {}
            ),
            "startedAt": started_at,
            "finishedAt": finished_at,
            "returnCode": return_code,
            **ran,
            "timedOut": timed_out,
            "stdout": "",
            "stderr": message,
            "codexStdoutRaw": "",
            "codexStderrRaw": message,
            "codexEventsJsonl": "",
            "codexLastMessage": "",
            "codexTrace": {
                "provider": "openai",
                "backend": "codex-exec",
                "model": model,
                "timeoutSeconds": timeout_seconds,
                **(
                    {}
                    if process is None
                    else {
                        "timedOut": timed_out,
                        "timeoutReason": timeout_reason,
                        "terminatedAfterOutput": terminated_after_output,
                        "processReturnCode": process.returncode,
                        "effectiveReturnCode": return_code,
                    }
                ),
                "error": message if missing else str(run_error),
            },
        }

    finished_at = utc_now()
    final_text = parsed["lastAssistantText"] or parsed["assistantText"]
    last_message_text = ""
    if last_message_file.exists():
        decoded_last_message = read_run_bytes(last_message_file).decode(
            errors="replace"
        )
        # The universal newlines Path.read_text gave this before.
        stripped_last_message = (
            decoded_last_message.replace("\r\n", "\n").replace("\r", "\n").strip()
        )
        last_message_text = redact_response_text(stripped_last_message)
        if last_message_text != stripped_last_message:
            # Codex wrote this file directly into the run dir; keep the
            # on-disk copy clean even if sealing fails before the artifact
            # write overwrites it.
            write_run_bytes(last_message_file, last_message_text.encode())
        if last_message_text:
            final_text = last_message_text
    if not final_text and parsed["lastError"]:
        final_text = str(parsed["lastError"])

    effective_return_code = process_return_code
    if final_text and (
        process_return_code == 0 or terminated_after_output or timed_out
    ):
        effective_return_code = 0

    return {
        "backend": "codex",
        "argv": logged_cmd,
        "networkAccess": network,
        "timeoutSeconds": timeout_seconds,
        **(
            {"workspaceMutations": workspace_mutations}
            if workspace_mutations is not None
            else {}
        ),
        "startedAt": started_at,
        "finishedAt": finished_at,
        "returnCode": effective_return_code,
        "processReturnCode": process_return_code,
        "timedOut": timed_out,
        "timeoutReason": timeout_reason,
        "terminatedAfterOutput": terminated_after_output,
        "stdout": final_text,
        "stderr": parsed["nonJsonStderr"] or stderr_text,
        "codexStdoutRaw": stdout_text,
        "codexStderrRaw": stderr_text,
        "codexEventsJsonl": parsed["eventsJsonl"],
        "codexLastMessage": last_message_text,
        "codexTrace": {
            "provider": "openai",
            "backend": "codex-exec",
            "auth": "codex-cli-subscription",
            "model": model,
            "searchEnabled": search,
            "sandbox": sandbox,
            "networkAccess": network,
            "reasoningEffort": reasoning_effort,
            "timeoutSeconds": timeout_seconds,
            "timedOut": timed_out,
            "timeoutReason": timeout_reason,
            "terminatedAfterOutput": terminated_after_output,
            "processReturnCode": process_return_code,
            "effectiveReturnCode": effective_return_code,
            "usage": parsed["usage"],
            "eventCount": len(parsed["events"]),
            "lastError": parsed["lastError"],
        },
    }


def command_hash(command_result: dict[str, Any] | None) -> str | None:
    if not command_result:
        return None
    return sha256_bytes(json.dumps(command_result.get("argv", [])).encode())


def append_command_artifacts(
    refs: list[dict[str, Any]],
    out_dir: pathlib.Path,
    *,
    prefix: str,
    command_result: dict[str, Any],
    created_at: str,
    stdout_artifact_type: str = "stdout",
    generation_ticket: dict[str, str] | None = None,
) -> dict[str, Any]:
    command_ticket = None
    if generation_ticket is not None:
        binding = ticket_manifest_binding(generation_ticket)
        command_ticket = {
            "ticketId": binding["ticketId"],
            "ticketPath": binding["ticketPath"],
        }
    refs.append(
        write_artifact(
            out_dir,
            "command",
            f"{prefix}command.json",
            json.dumps(
                {
                    "backend": command_result["backend"],
                    "argv": [redact_text(str(arg)) for arg in command_result["argv"]],
                    **(
                        {"generationTicket": command_ticket}
                        if command_ticket is not None
                        else {}
                    ),
                    **(
                        {"networkAccess": command_result["networkAccess"]}
                        if "networkAccess" in command_result
                        else {}
                    ),
                    **(
                        {"toolEvidence": command_result["toolEvidence"]}
                        if "toolEvidence" in command_result
                        else {}
                    ),
                    **(
                        {"timeoutSeconds": command_result["timeoutSeconds"]}
                        if "timeoutSeconds" in command_result
                        else {}
                    ),
                    **(
                        {"workspaceMutations": command_result["workspaceMutations"]}
                        if "workspaceMutations" in command_result
                        else {}
                    ),
                    "returnCode": command_result["returnCode"],
                    "processReturnCode": command_result.get("processReturnCode"),
                    "timedOut": command_result.get("timedOut", False),
                    "timeoutReason": command_result.get("timeoutReason"),
                    "terminatedAfterOutput": command_result.get(
                        "terminatedAfterOutput"
                    ),
                    "startedAt": command_result["startedAt"],
                    "finishedAt": command_result["finishedAt"],
                },
                indent=2,
            ),
            created_at,
        )
    )
    if "toolEvidence" in command_result:
        refs.append(
            write_artifact(
                out_dir,
                "tool_evidence",
                f"{prefix}tool_evidence.json",
                command_result["toolEvidenceRaw"],
                created_at,
            )
        )
        refs.append(
            write_artifact(
                out_dir,
                "tool_evidence_verification",
                f"{prefix}tool_evidence_verification.json",
                json.dumps(command_result["toolEvidenceVerification"], indent=2) + "\n",
                created_at,
            )
        )
    if command_result.get("codexStdoutRaw") is not None:
        refs.append(
            write_artifact(
                out_dir,
                "codex_stdout_jsonl",
                f"{prefix}codex_stdout.jsonl",
                command_result["codexStdoutRaw"],
                created_at,
            )
        )
    if command_result.get("codexStderrRaw") is not None:
        refs.append(
            write_artifact(
                out_dir,
                "codex_stderr_log",
                f"{prefix}codex_stderr.log",
                command_result["codexStderrRaw"],
                created_at,
            )
        )
    if command_result.get("codexEventsJsonl") is not None:
        refs.append(
            write_artifact(
                out_dir,
                "codex_events_jsonl",
                f"{prefix}codex_events.jsonl",
                command_result["codexEventsJsonl"],
                created_at,
            )
        )
    if command_result.get("codexLastMessage") is not None:
        refs.append(
            write_artifact(
                out_dir,
                "codex_last_message",
                f"{prefix}codex_last_message.txt",
                command_result["codexLastMessage"],
                created_at,
            )
        )
    if command_result.get("codexTrace") is not None:
        refs.append(
            write_artifact(
                out_dir,
                "codex_trace",
                f"{prefix}codex_trace.json",
                json.dumps(command_result["codexTrace"], indent=2),
                created_at,
            )
        )
    stdout_ref = write_artifact(
        out_dir,
        stdout_artifact_type,
        f"{prefix}stdout.txt",
        command_result["stdout"],
        created_at,
    )
    refs.append(stdout_ref)
    refs.append(
        write_artifact(
            out_dir,
            "stderr",
            f"{prefix}stderr.txt",
            command_result["stderr"],
            created_at,
        )
    )
    return stdout_ref


def build_pre_submit_review_prompt(
    *,
    series: str,
    period: str,
    conditional: str | None,
    target_context: dict[str, Any] | None,
    original_prompt: str,
    draft_response: str,
    prompt_mode: str = "full",
) -> str:
    conditional_line = conditional if conditional else "null"
    target_context_block = format_target_context(target_context)
    target_context_text = f"\n{target_context_block}\n" if target_context_block else ""
    enforce_policy_chain = bool(conditional) and prompt_mode in {"fast", "full"}
    policy_chain_review_item = (
        "10. For a conditional draft, require a reasoning step beginning "
        "exactly `Policy chain:` that decomposes the touched population with a "
        "fetched count, propagation to the measured quantity, offsetting "
        "responses, and timing or lag. The step must either cite a fetched "
        "precedent URL also listed exactly in sourceContext, or state `no "
        "fetched precedent` with a numeric policy-term bound and a "
        "low-confidence label. A missing or noncompliant step requires "
        "REQUEST_CHANGES with a blocking policy_chain fix. Compare the policy "
        "effect's direction and size with the cited precedent and flag any "
        "inconsistency.\n"
        if enforce_policy_chain
        else ""
    )
    review_decision_field = (
        '  "decision": "APPROVE|REQUEST_CHANGES",\n' if enforce_policy_chain else ""
    )
    policy_chain_rubric_item = "|policy_chain" if enforce_policy_chain else ""
    return (
        "# Thesis pre-submit forecast review\n\n"
        "You are a reviewer for a forecast before publication. Review the "
        "draft forecast, the target spec, cited public evidence, and any "
        "relevant local repo context or prior traces if useful. This extra "
        "context is optional; do not require it when the draft is already "
        "clear. Do not use future outcomes, private knowledge, or hidden "
        "chain-of-thought. Do not produce a replacement forecast.\n\n"
        "# Target\n"
        f"- series: {series}\n"
        f"- period: {period}\n"
        f"- conditional: {conditional_line}\n\n"
        f"{target_context_text}"
        "# Rubric\n"
        "Check these items and name concrete fixes when needed:\n"
        "1. Exact resolver, source, first-print rule, and resolution date.\n"
        "2. Base-rate or persistence prior stated before inside-view updates.\n"
        "3. Time-series/model prior used or explicitly ruled out.\n"
        "4. Current evidence justifies material movement from the prior.\n"
        "5. Interval size comes from realized volatility or explicit uncertainty.\n"
        "6. A compact Prior/update/interval step names the prior, historical "
        "sample, adjustment components, interval method, and implied bounds.\n"
        "7. Tail scenarios are concrete and tied to the target.\n"
        "8. Point, interval, final forecast step, and JSON fields are coherent.\n"
        "9. No leakage, catalog point/interval circularity, subjective "
        "resolver, or unit ambiguity.\n"
        f"{policy_chain_review_item}"
        "\n"
        "# Required response\n"
        "Return JSON only, with this shape:\n"
        "{\n"
        f"{review_decision_field}"
        '  "summary": "one sentence",\n'
        '  "requiredFixes": [\n'
        "    {\n"
        '      "rubricItem": "resolver|base_rate|model_prior|update|'
        f"interval|prior_update_interval|tails|coherence|leakage"
        f'{policy_chain_rubric_item}",\n'
        '      "severity": "warning|blocking",\n'
        '      "summary": "specific issue",\n'
        '      "actionRequested": "specific change requested"\n'
        "    }\n"
        "  ],\n"
        '  "optionalSuggestions": ["short suggestions"]\n'
        "}\n\n"
        "# Original forecaster prompt hash material\n"
        f"{sha256_bytes(original_prompt.encode())}\n\n"
        "# Draft forecast response\n"
        f"{draft_response}\n"
    )


def build_revision_prompt(
    *,
    original_prompt: str,
    draft_response: str,
    review_response: str,
) -> str:
    return (
        f"{original_prompt}\n\n"
        "# Pre-submit review loop\n\n"
        "You already drafted the response below. A reviewer then checked the "
        "draft against the Thesis rubric. Produce the final JSON forecast now.\n\n"
        "Rules for the final submission:\n"
        "- Return exactly one JSON object and no Markdown.\n"
        "- Use only pre-resolution public evidence available to the draft.\n"
        "- Accept reviewer fixes only when they improve resolver clarity, "
        "source grounding, base-rate discipline, uncertainty calibration, or "
        "internal coherence.\n"
        "- Add a public reasoning text step beginning with "
        '"Review disposition:" that states which critique items were accepted '
        "or rejected. Keep this concise; do not reveal hidden chain-of-thought.\n"
        "- Put the Review disposition text step before the final forecast step.\n"
        "- The final reasoning step must be the forecast step, and its numbers "
        "must exactly match pointEstimate, ciLow, and ciHigh.\n\n"
        "# Draft forecast response\n"
        f"{draft_response}\n\n"
        "# Reviewer critique\n"
        f"{review_response}\n\n"
        "Emit the final JSON object only.\n"
    )


def parse_review_payload(text: str) -> dict[str, Any]:
    try:
        payloads = extract_json_payload(text)
    except ValueError:
        return {
            "summary": text.strip().splitlines()[0][:240] if text.strip() else "",
            "requiredFixes": [],
            "optionalSuggestions": [],
        }
    payload = payloads[0] if payloads else {}
    return payload if isinstance(payload, dict) else {}


def build_pre_submit_review_metadata(
    *,
    status: str,
    requested_at: str,
    review_result: dict[str, Any] | None,
    review_payload: dict[str, Any] | None,
    draft_ref: dict[str, Any] | None,
    review_ref: dict[str, Any] | None,
    revision_prompt_ref: dict[str, Any] | None,
    normalized_cells: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    def _review_collection(value: Any) -> list[Any]:
        # Reviewer-agent JSON may hand back a scalar, string, or object
        # where a list belongs: list() on a number raises after
        # validation (losing the run record), and list() on a string
        # explodes it into per-character findings. Anything non-list
        # becomes a single malformed row for the item guard below.
        if value is None:
            return []
        if isinstance(value, list):
            return value
        return [value]

    fixes = _review_collection((review_payload or {}).get("requiredFixes"))
    suggestions = _review_collection((review_payload or {}).get("optionalSuggestions"))
    findings: list[dict[str, Any]] = []
    for index, fix in enumerate(fixes):
        if not isinstance(fix, dict):
            # Malformed reviewer output (a bare number or string in the
            # list) is still a finding worth keeping — never a crash
            # that loses the run record.
            fix = {"summary": str(fix)}
        findings.append(
            {
                "findingId": f"review.finding.{index + 1}",
                "severity": str(fix.get("severity") or "warning"),
                "rubricItem": str(fix.get("rubricItem") or "review"),
                # A dict row with no usable summary still leaves its
                # content in the record rather than an empty finding.
                "summary": str(fix.get("summary") or "").strip() or str(fix),
                "actionRequested": str(fix.get("actionRequested") or "").strip()
                or None,
            }
        )
    for index, suggestion in enumerate(suggestions):
        findings.append(
            {
                "findingId": f"review.suggestion.{index + 1}",
                "severity": "info",
                "rubricItem": "optional_suggestion",
                "summary": str(suggestion).strip(),
            }
        )

    disposition_text = extract_review_disposition(normalized_cells or [])
    dispositions = [
        {
            "findingId": finding["findingId"],
            "decision": (
                "accepted"
                if disposition_text and finding["severity"] != "info"
                else "not_applicable"
            ),
            "rationale": disposition_text
            or "No explicit review disposition was found in the final public trace.",
            "forecastChanged": bool(disposition_text and finding["severity"] != "info"),
        }
        for finding in findings
    ]

    summary = str((review_payload or {}).get("summary") or "").strip()
    if not summary:
        summary = (
            "Pre-submit review completed and was recorded before publication."
            if status == "completed"
            else f"Pre-submit review status: {status.replace('_', ' ')}."
        )

    return without_none(
        {
            "schemaVersion": "thesis_pre_submit_review_v1",
            "status": status,
            "requestedAt": requested_at,
            "reviewer": {
                "agent": "thesis.pre_submit_reviewer",
                "model": infer_command_model(review_result),
                "promptVersion": "pre-submit-review-v0.1",
                "commandHash": command_hash(review_result),
            },
            "draftArtifactPath": draft_ref.get("path") if draft_ref else None,
            "reviewArtifactPath": review_ref.get("path") if review_ref else None,
            "revisionPromptPath": (
                revision_prompt_ref.get("path") if revision_prompt_ref else None
            ),
            "findings": findings,
            "dispositions": dispositions,
            "summary": summary,
        }
    )


def without_none(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: without_none(entry)
            for key, entry in value.items()
            if entry is not None
        }
    if isinstance(value, list):
        return [without_none(entry) for entry in value]
    return value


def extract_review_disposition(cells: list[dict[str, Any]]) -> str | None:
    for cell in cells:
        for step in cell.get("reasoning", []):
            if not isinstance(step, dict):
                continue
            text = str(step.get("text") or "")
            if text.lower().startswith("review disposition:"):
                return text
    return None


def infer_command_model(command_result: dict[str, Any] | None) -> str | None:
    if not command_result:
        return None

    argv = command_result.get("argv") or []
    for index, arg in enumerate(argv):
        if arg in {"-m", "--model"} and index + 1 < len(argv):
            return str(argv[index + 1])
        if isinstance(arg, str) and arg.startswith("--model="):
            return arg.split("=", 1)[1]

    stderr = str(command_result.get("stderr") or "")
    match = re.search(r"(?im)^model:\s*(\S+)\s*$", stderr)
    return match.group(1) if match else None


def stamp_runtime_invocation(
    meta: dict[str, Any],
    command_result: dict[str, Any] | None,
) -> dict[str, Any]:
    runtime_meta = dict(meta)
    runtime_model = infer_command_model(command_result)
    if runtime_model and runtime_model != runtime_meta.get("model"):
        runtime_meta["configuredModel"] = runtime_meta.get("model")
        runtime_meta["model"] = runtime_model
    return runtime_meta


def registration_binding(
    target_context: dict[str, Any] | None,
) -> dict[str, Any]:
    if not target_context:
        return {}
    return {
        key: target_context[key]
        for key in (
            "registrationCommit",
            "targetContentHash",
            "targetRegistrationPath",
            "registeredAtUtc",
        )
        if target_context.get(key) not in (None, "")
    }


def pin_comparison_contract(
    cell: dict[str, Any],
    target_context: dict[str, Any] | None,
) -> None:
    """Comparison cells are graded against the published target's resolution
    contract, so the sealed cell carries that contract verbatim; the model's
    own resolver wording stays in the parsed cells and trace. Units are
    deliberately not pinned — a unit drift must fail validation rather than
    relabel the forecast numbers."""

    if not target_context or target_context.get("comparisonTarget") is not True:
        return
    for cell_key, context_key in (
        ("slug", "catalogSlug"),
        ("country", "country"),
        ("resolutionDate", "resolutionDate"),
        ("resolutionSource", "resolutionSource"),
        ("resolutionSourceUrl", "resolutionSourceUrl"),
        ("resolutionRule", "resolutionRule"),
    ):
        value = target_context.get(context_key)
        if cell_key == "resolutionDate" and value in (None, ""):
            # A release-calendar registration binds no resolutionDate, so the
            # comparison context carries the published forecast's resolver
            # date separately (strategy_targets.published_target).
            value = target_context.get("publishedResolutionDate")
        if value not in (None, ""):
            cell[cell_key] = value


FAILED_STAGE_LABELS = {
    "draft_failed": "draft forecaster",
    "review_failed": "pre-submit reviewer",
    "revision_failed": "revision forecaster",
}


def stage_failure(
    command_result: dict[str, Any] | None,
    hygiene_mutations: list[str],
    review_status: str | None,
) -> tuple[str, str] | None:
    """The failure phase and message a run records before parsing, if any.

    Only a run whose agent stages all succeeded may seal cells. The publisher
    replays the validator on every sealed cells payload and refuses the whole
    batch when the replay disagrees with the run's status, so a run that
    failed for any reason other than validation must never carry cells that
    validate. Such a run is recorded as a failed trace instead, before any
    post-parse artifact exists, and custody verifies it with the
    parse-failure inventory.

    A stage whose tool evidence failed replay or native binding cannot vouch
    for its output, nor can one that mutated the workspace (the runner's own
    validator reads that workspace), nor one that exited nonzero, timed out,
    or was refused by the ticket stream binding. The stage's output stays in
    stdout.txt and raw_response.txt.
    """

    if command_result is None:
        return None
    evidence_failure = command_result.get("toolEvidenceFailure")
    if evidence_failure:
        return "tool_evidence", str(evidence_failure)
    if hygiene_mutations:
        return (
            "workspace_hygiene",
            "agent stage mutated the workspace "
            f"({len(hygiene_mutations)} violation(s)): {hygiene_mutations[0]}",
        )
    return_code = command_result["returnCode"]
    if return_code == 0:
        return None
    label = FAILED_STAGE_LABELS.get(review_status or "", "agent command")
    message = f"{label} exited {return_code}"
    if command_result.get("timedOut"):
        message += " after timing out"
    trace = command_result.get("codexTrace")
    last_error = trace.get("lastError") if isinstance(trace, dict) else None
    if isinstance(last_error, str) and last_error:
        message += f": {last_error}"
    return "command", message


def write_failure_manifest(
    out_dir: pathlib.Path,
    run_at: str,
    args: argparse.Namespace,
    meta: dict[str, Any],
    refs: list[dict[str, Any]],
    phase: str,
    message: str,
    command_result: dict[str, Any] | None,
    target_context: dict[str, Any] | None = None,
    *,
    checkout_sha: str | None = None,
    generation_ticket: dict[str, str] | None = None,
    workspace_hygiene: dict[str, Any] | None = None,
) -> dict[str, Any]:
    error = {
        "phase": phase,
        "message": message,
        "command": (
            {
                "returnCode": command_result["returnCode"],
                "timedOut": command_result.get("timedOut", False),
            }
            if command_result
            else None
        ),
    }
    refs.append(
        write_artifact(
            out_dir,
            "error",
            "error.json",
            json.dumps(error, indent=2),
            run_at,
        )
    )
    manifest = {
        "schemaVersion": "thesis_analyst_run_manifest_v1",
        "createdAt": run_at,
        "runStartedAt": run_at,
        "series": args.series,
        "period": args.period,
        "conditional": args.conditional,
        "targetContext": target_context,
        **registration_binding(target_context),
        "promptMode": args.prompt_mode,
        "agent": meta,
        **(
            {"workspaceHygiene": workspace_hygiene}
            if workspace_hygiene is not None
            else {}
        ),
        "ok": False,
        "cellsPath": None,
        "artifacts": refs,
        "validation": None,
        "error": error,
    }
    return finalize_manifest(
        out_dir,
        run_at,
        manifest,
        refs,
        checkout_sha=checkout_sha,
        generation_ticket=generation_ticket,
    )


AGENT_JSON_MAX_DEPTH = 200


def _json_depth_exceeds(value: Any, limit: int) -> bool:
    """Whether a decoded JSON value nests containers more than limit deep."""
    pending = [(value, 1)]
    while pending:
        item, depth = pending.pop()
        if isinstance(item, dict):
            children = item.values()
        elif isinstance(item, list):
            children = item
        else:
            continue
        if depth > limit:
            return True
        pending.extend((child, depth + 1) for child in children)
    return False


def extract_json_payload(text: str) -> list[dict]:
    """The first object, or array of objects, in agent output.

    Raises ValueError for any failure to find one, so the run records it as
    a parse failure. That includes output the decoder cannot represent: an
    integer past Python's digit limit, JSON nested past the decoder's stack,
    or any value nested deeper than AGENT_JSON_MAX_DEPTH, which the
    recursive steps after parsing could not walk.
    """
    stripped = text.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", stripped, flags=re.S)
    if fenced:
        stripped = fenced.group(1).strip()

    decoder = json.JSONDecoder()
    for index, char in enumerate(stripped):
        if char not in "[{":
            continue
        try:
            payload, _end = decoder.raw_decode(stripped[index:])
        except json.JSONDecodeError:
            continue
        except RecursionError as exc:
            # Raise rather than try the next bracket: every bracket inside
            # this value would be decoded again, quadratic in its depth.
            raise ValueError("agent output nests JSON too deeply to decode") from exc
        except ValueError as exc:
            # Valid JSON Python will not represent, such as an integer past
            # the digit limit.
            raise ValueError(
                f"agent output holds JSON the decoder cannot represent: {exc}"
            ) from exc
        if _json_depth_exceeds(payload, AGENT_JSON_MAX_DEPTH):
            raise ValueError(
                f"agent output nests JSON more than {AGENT_JSON_MAX_DEPTH} levels deep"
            )
        if isinstance(payload, dict):
            return [payload]
        if isinstance(payload, list) and all(
            isinstance(item, dict) for item in payload
        ):
            return payload
    raise ValueError("No JSON object or array found in agent output")


def _reject_unencodable_numbers(value: Any, path: str = "cell") -> None:
    """Refuse numbers later stages cannot canonicalize or seal.

    Oversized integers overflow float conversion at seal time and
    non-finite or near-overflow floats crash custody canonicalization —
    both AFTER the guarded stages, leaving no run record. Catching them
    here turns the whole class into ordinary normalize failures.
    """

    if isinstance(value, bool):
        return
    if isinstance(value, int):
        if abs(value) > 2**53:
            raise RuntimeError(
                f"{path} carries an integer outside the exactly representable range"
            )
    elif isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise RuntimeError(f"{path} carries a non-finite number")
        if abs(value) > 1e300:
            raise RuntimeError(f"{path} carries a float too large to canonicalize")
    elif isinstance(value, dict):
        for key, item in value.items():
            _reject_unencodable_numbers(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _reject_unencodable_numbers(item, f"{path}[{index}]")


def normalize_cells(parsed_path: pathlib.Path, normalized_path: pathlib.Path) -> None:
    completed = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "normalize_spawn_json.py"),
            str(parsed_path),
            str(normalized_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            "normalize_spawn_json.py failed:\n"
            f"stdout:\n{completed.stdout}\n\nstderr:\n{completed.stderr}"
        )


def seal_normalized_cells(
    cells: list[dict[str, Any]],
    *,
    conditional: str | None,
    run_started_at: str,
    sealed_at: str,
    prompt_mode: str,
    target_context: dict[str, Any] | None,
) -> dict[str, Any] | list[dict[str, Any]]:
    """Apply every trusted post-normalization stamp and materialize CDFs."""

    if conditional:
        for cell in cells:
            cell["type"] = "conditional"
    binding = registration_binding(target_context)
    for cell in cells:
        agent_run_at = cell.get("runAt")
        if agent_run_at and agent_run_at != sealed_at:
            cell["agentReportedRunAt"] = agent_run_at
        cell["runStartedAt"] = run_started_at
        cell["runAt"] = sealed_at
        cell["promptMode"] = prompt_mode
        cell.update(binding)
        pin_comparison_contract(cell, target_context)
    return materialize_run_distributions(cells)


POLICY_CHAIN_URL_RE = re.compile(r"https?://[^\s<>'\"`]+")
POLICY_CHAIN_TERM_RE = r"(?:policy[- ](?:term|effect)|effect[- ](?:size|term))"
POLICY_CHAIN_BOUND_CUE_RE = (
    r"(?:bound(?:ed)?(?:\s+(?:between|from|to|at|by))?|"
    r"(?:in\s+the\s+)?range(?:d)?(?:\s+(?:between|from|of))?|"
    r"between|at most|no more than)"
)
POLICY_CHAIN_NUMBER_RE = (
    r"(?<![\w.])(?:[+\-±]\s*)?"
    r"(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)(?![\w.])"
)
POLICY_CHAIN_BOUND_RE = re.compile(
    rf"(?:\b{POLICY_CHAIN_TERM_RE}\b\s+(?:is\s+)?"
    rf"{POLICY_CHAIN_BOUND_CUE_RE}|"
    rf"\bbound(?:ed)?\s+(?:the\s+)?{POLICY_CHAIN_TERM_RE}\b"
    rf"(?:\s+(?:between|from|to|at|by))?)"
    rf"\s*(?:is\s*)?(?::|=)?\s*[\[(]?\s*{POLICY_CHAIN_NUMBER_RE}|"
    rf"\b{POLICY_CHAIN_TERM_RE}\b\s+(?:is\s+)?within\s+"
    rf"±\s*{POLICY_CHAIN_NUMBER_RE}",
    re.IGNORECASE,
)
POLICY_CHAIN_INEQUALITY_BOUND_RE = re.compile(
    rf"{POLICY_CHAIN_NUMBER_RE}\s*(?:<=|≤)\s*"
    rf"\b{POLICY_CHAIN_TERM_RE}\b\s*(?:<=|≤)\s*"
    rf"{POLICY_CHAIN_NUMBER_RE}",
    re.IGNORECASE,
)
POLICY_CHAIN_LOW_CONFIDENCE_RE = re.compile(
    rf"(?:\blow-confidence\s+{POLICY_CHAIN_TERM_RE}\b|"
    rf"\b{POLICY_CHAIN_TERM_RE}\b\s*(?::|-)?\s*"
    rf"(?:is\s+|remains\s+|(?:is\s+)?label(?:ed)?(?:\s+as)?\s+)?"
    rf"\blow-confidence\b|"
    rf"\blabel(?:ed)?\s+(?:the\s+)?{POLICY_CHAIN_TERM_RE}\b\s+"
    rf"(?:as\s+)?\blow-confidence\b)",
    re.IGNORECASE,
)


def policy_chain_urls(text: str) -> list[str]:
    """Extract cited HTTP(S) URLs without surrounding prose punctuation."""

    urls = []
    for match in POLICY_CHAIN_URL_RE.findall(text):
        url = match.rstrip(".,;:!?")
        for closing, opening in ((")", "("), ("]", "["), ("}", "{")):
            while url.endswith(closing) and url.count(closing) > url.count(opening):
                url = url[:-1]
        try:
            parsed = urlparse(url)
            hostname = parsed.hostname
        except ValueError:
            continue
        if parsed.scheme in {"http", "https"} and hostname:
            urls.append(url)
    return urls


def has_numeric_policy_term_bound(text: str) -> bool:
    """Recognize an explicit effect bound without accepting confidence levels."""

    if POLICY_CHAIN_INEQUALITY_BOUND_RE.search(text):
        return True
    for match in POLICY_CHAIN_BOUND_RE.finditer(text):
        suffix = text[match.end() :]
        confidence_suffix = re.match(
            r"[-\s]*(?:(?:%|percent(?:age)?|pct|per[-\s]+cent)[-\s]*)?"
            r"(?:level[-\s]+of[-\s]+)?confidence\b",
            suffix,
            re.IGNORECASE,
        )
        if not confidence_suffix:
            return True
    return False


def conditional_policy_chain_errors(cell: dict[str, Any]) -> list[str]:
    """Validate the fetched-precedent branch for ordinary conditional runs."""

    if cell.get("type") != "conditional":
        return []
    reasoning = cell.get("reasoning")
    policy_steps = []
    if isinstance(reasoning, list):
        policy_steps = [
            step["text"]
            for step in reasoning
            if isinstance(step, dict)
            and isinstance(step.get("text"), str)
            and step["text"].startswith("Policy chain:")
        ]
    if not policy_steps:
        return [
            "conditional policy chain: missing reasoning step beginning exactly "
            "'Policy chain:'"
        ]

    source_context = cell.get("sourceContext")
    source_urls = (
        {entry for entry in source_context if isinstance(entry, str)}
        if isinstance(source_context, list)
        else set()
    )
    all_errors = []
    for text in policy_steps:
        errors = []
        if "no fetched precedent" in text:
            text_without_urls = POLICY_CHAIN_URL_RE.sub("", text)
            if not has_numeric_policy_term_bound(text_without_urls):
                errors.append(
                    "conditional policy chain: 'no fetched precedent' path must "
                    "state a numeric policy-term bound"
                )
            if not POLICY_CHAIN_LOW_CONFIDENCE_RE.search(text_without_urls):
                errors.append(
                    "conditional policy chain: 'no fetched precedent' path must "
                    "label the policy term low-confidence"
                )
        else:
            cited_urls = policy_chain_urls(text)
            if not cited_urls:
                errors.append(
                    "conditional policy chain: Policy chain step must cite a "
                    "precedent URL also listed exactly in sourceContext or contain "
                    "exact phrase 'no fetched precedent'"
                )
            else:
                for url in cited_urls:
                    if url not in source_urls:
                        errors.append(
                            "conditional policy chain: precedent URL in Policy chain "
                            "step is not listed exactly in sourceContext: "
                            f"{url!r}"
                        )
        for error in errors:
            if error not in all_errors:
                all_errors.append(error)
    return all_errors


def validate_cells(
    cells: list[dict],
    allow_existing_slug: bool = False,
    target_context: dict[str, Any] | None = None,
    prompt_mode: str = "full",
    collision_exclusion: pathlib.Path | None = None,
    generation_ticket: dict[str, Any] | None = None,
    agent_version: Any = HISTORY_FLOOR_AGENT_VERSION,
    checkout_sha: Any = None,
    series: Any = None,
    target_period: Any = None,
    history_registry_root: pathlib.Path | None = None,
    trusted_strategy_target: dict[str, Any] | None = None,
    strategy_run_dir: pathlib.Path | None = None,
    strategy_run_relative: pathlib.PurePosixPath | None = None,
) -> dict[str, Any]:
    sys.path.insert(0, str(SCRIPTS))
    try:
        from spawned_cells_to_ts import existing_slugs, validate  # type: ignore
    finally:
        if sys.path[0] == str(SCRIPTS):
            sys.path.pop(0)

    taken = existing_slugs(
        ROOT / "site" / "src" / "data",
        collision_exclusion or ROOT / "__runner__.ts",
    )
    seen: set[str] = set()
    rows = []
    ok = True
    trusted_history_authorization = None
    authorization_error = None
    strategy_errors: list[str] = []
    if trusted_strategy_target is not None:
        from strategy_generation import bounded_strategy_evidence_errors

        if strategy_run_dir is None or strategy_run_relative is None:
            strategy_errors = ["bounded strategy lacks native run evidence"]
        else:
            strategy_errors = bounded_strategy_evidence_errors(
                strategy_run_dir, strategy_run_relative, trusted_strategy_target
            )
    if any(history_floor_requires_authorization(cell, agent_version) for cell in cells):
        try:
            trusted_history_authorization = reviewed_history_floor_authorization(
                history_registry_root or ROOT,
                checkout_sha=checkout_sha,
                series=series,
                target_period=target_period,
            )
        except ValueError as exc:
            authorization_error = str(exc)
    for cell in cells:
        errors = validate(
            cell,
            taken | seen,
            target_context=target_context,
            generation_ticket=generation_ticket,
            agent_version=agent_version,
            trusted_history_authorization=trusted_history_authorization,
            trusted_strategy_target=trusted_strategy_target,
        )
        errors.extend(strategy_errors)
        if allow_existing_slug:
            errors = [error for error in errors if "slug collides" not in error]
        if authorization_error:
            errors.append(
                "cannot authenticate reviewed history-floor authorization: "
                + authorization_error
            )
        errors.extend(target_context_validation_errors(cell, target_context))
        if prompt_mode in {"fast", "full"}:
            errors.extend(conditional_policy_chain_errors(cell))
        if prompt_mode in {"ladder", "ladder_v2"}:
            errors.extend(ladder_validation_errors(cell))
        if errors:
            ok = False
        else:
            seen.add(cell["slug"])
        rows.append({"slug": cell.get("slug", "?"), "ok": not errors, "errors": errors})
    return {"ok": ok, "cells": rows}


def target_context_validation_errors(
    cell: dict[str, Any],
    target_context: dict[str, Any] | None,
) -> list[str]:
    if not target_context:
        return []
    checks = [
        ("catalogSlug", "slug"),
        ("country", "country"),
        ("targetUnit", "unit"),
        ("dataPointId", "dataPointId"),
        ("resolutionDate", "resolutionDate"),
        ("targetRegistrationPath", "targetRegistrationPath"),
        ("targetContentHash", "targetContentHash"),
        ("registrationCommit", "registrationCommit"),
        ("registeredAtUtc", "registeredAtUtc"),
        # A preregistered conditional arm binds the exact legal-state text;
        # the model must repeat it verbatim in conditionalOn, or the site's
        # exact-match condition registry could not gate the published cell.
        ("conditional", "conditionalOn"),
    ]
    errors = []
    for context_key, cell_key in checks:
        if (
            context_key == "resolutionDate"
            and target_context.get("resolutionDateBasis") == "resolve-by-bound"
        ):
            # The bounded branch below owns the required, canonical bound and
            # its byte equality. Calendar/default targets keep this literal
            # target-context comparison unchanged.
            continue
        expected = target_context.get(context_key)
        if expected in (None, ""):
            continue
        actual = cell.get(cell_key)
        if not canonical_equal(actual, expected):
            errors.append(
                f"{cell_key} {actual!r} does not match target context "
                f"{context_key} {expected!r}"
            )
    published_date = target_context.get("publishedResolutionDate")
    if target_context.get("comparisonTarget") is True and published_date not in (
        None,
        "",
    ):
        if not canonical_equal(cell.get("resolutionDate"), published_date):
            errors.append(
                f"resolutionDate {cell.get('resolutionDate')!r} does not match "
                f"the published comparison resolver date {published_date!r}"
            )
    binding = target_context.get("sourceBinding")
    if isinstance(binding, dict) and binding.get("sourceUrl"):
        allowed = {
            (urlparse(str(url)).hostname or "").lower()
            for url in (
                binding.get("allowedHosts")
                and [f"https://{h}" for h in binding["allowedHosts"]]
                or [binding["sourceUrl"]]
            )
        }
        allowed.discard("")
        actual_host = (
            urlparse(str(cell.get("resolutionSourceUrl") or "")).hostname or ""
        ).lower()
        if not allowed or actual_host not in allowed:
            errors.append(
                "resolutionSourceUrl host "
                f"{actual_host!r} is not among the preregistered source "
                f"binding hosts {sorted(allowed)!r}"
            )
    errors.extend(first_print_resolution_rule_errors(cell, target_context))
    errors.extend(bounded_announcement_errors(cell, target_context))
    errors.extend(history_anchor_errors(cell, target_context))
    return errors


def bounded_announcement_errors(
    cell: dict[str, Any],
    target_context: dict[str, Any],
) -> list[str]:
    """Require cell byte-echoes for a resolve-by-bound target.

    The attested publisher authenticates the actual announcement fetch from
    raw Codex draft/final events.  Model-authored reasoning tokens are not
    fetch evidence.
    """

    basis = target_context.get("resolutionDateBasis", "release-calendar")
    if basis == "release-calendar":
        return []
    if basis != "resolve-by-bound":
        return [f"unsupported target resolutionDateBasis {basis!r}"]
    errors = []
    registered_bound = target_context.get("resolutionDate")
    canonical_bound = False
    if isinstance(registered_bound, str) and re.fullmatch(
        r"\d{4}-\d{2}-\d{2}", registered_bound
    ):
        try:
            canonical_bound = (
                datetime.strptime(registered_bound, "%Y-%m-%d").date().isoformat()
                == registered_bound
            )
        except ValueError:
            canonical_bound = False
    if not canonical_bound:
        errors.append(
            "resolve-by-bound target has no canonical registered resolutionDate bound"
        )
    elif cell.get("resolutionDate") != registered_bound:
        errors.append(
            "resolutionDate must byte-echo the registered resolve-by bound "
            f"{registered_bound!r}"
        )
    binding = target_context.get("sourceBinding")
    announcement_url = binding.get("sourceUrl") if isinstance(binding, dict) else None
    if not isinstance(announcement_url, str) or not announcement_url:
        errors.append(
            "resolve-by-bound target has no registered official announcement "
            "URL in sourceBinding.sourceUrl"
        )
        return errors

    if cell.get("resolutionSourceUrl") != announcement_url:
        errors.append(
            "resolutionSourceUrl must byte-echo the resolve-by-bound official "
            f"announcement URL {announcement_url!r}"
        )
    return errors


def history_anchor_errors(
    cell: dict[str, Any],
    target_context: dict[str, Any],
) -> list[str]:
    """Fail closed when fetched history contradicts operator-verified anchors.

    `anchors` in the target context maps a period token to the official value
    verified out-of-band from the resolver's own source. Current cells match
    that token through their canonical period object. Pre-2.5.10 cells retain
    the hardened label parser below for replay compatibility.
    Anchors are deliberately NOT injected into the prompt
    (format_target_context omits the key): the agent must fetch its base
    rate independently, and this gate refuses runs whose fetched values
    carry a wrong series, vintage, or artifact-derived lineage — the
    spawn-time mirror of the resolve-time anchor checks in
    resolve_pending.py. An anchored period must appear in the history, and
    at least one entry mentioning it must match the anchor within
    max(0.5%, 0.05) — the slack covers rounding, never a vintage swap.
    """
    anchors = target_context.get("anchors")
    if not isinstance(anchors, dict) or not anchors:
        return []
    history = cell.get("historicalContext") or []
    errors = []

    quarter_key = re.compile(r"^(\d{4})[-_ ]?[Qq]([1-4])$|^[Qq]([1-4])[-_ ]?(\d{4})$")
    strict_cluster = re.compile(r"^(\d{4})[- ]?[Qq]([1-4])$|^[Qq]([1-4])[- ]?(\d{4})$")

    # Raw non-ASCII non-letter content folds to this sentinel instead
    # of its NFKC image, so a fullwidth ！ cannot launder into ASCII
    # prose before gap classification (review round eight: 430 of 437
    # compatibility characters bypassed that way). Private-use, so the
    # raw-label guard has already rejected any genuine occurrence.
    poison_mark = "\ue000"

    def fold(label: str) -> str:
        chars = []
        for ch in label:
            if not ch.isascii():
                cat = unicodedata.category(ch)
                if cat == "Nd":
                    # True decimal digits fold to ASCII.
                    chars.append(str(unicodedata.digit(ch)))
                    continue
                if not ch.isalpha():
                    # Symbols, punctuation, and No/Nl numerals keep
                    # their taint through folding.
                    chars.append(poison_mark)
                    continue
                # Letters (including fullwidth Ｑ) fold normally.
                chars.append(unicodedata.normalize("NFKC", ch))
                continue
            chars.append(ch)
        folded = unicodedata.normalize("NFKC", "".join(chars))
        folded = re.sub(r"[‐‑‒–—―−]", "-", folded)
        return re.sub(r"\s+", " ", folded)

    cluster_chars = set("0123456789IVXivxQq")
    cluster_seps = set(" -/._()")

    def quarter_label_tokens(label: str) -> set[str] | None:
        """Whitelist-only quarter reading of a history label.

        Returns the canonical quarter tokens the label names, or None
        to REJECT it. Grammar (review rounds four and five): the folded
        label splits into maximal cluster-alphabet segments; segments
        connected by pure separator RUNS form a group. A group that
        contains a Q and any numeral content (digit or Roman) is
        quarter-relevant, and EVERY segment in it must itself be a
        whitelisted strict token — an orphan numeral, year, or Roman
        chained beside a quarter ("2026 Q1 / 2", "2027 (2026 Q1)")
        rejects the label, while "2026 Q1 (2026Q1)" stays open because
        both segments are strict. A bare Q with no numeral content in
        its group is prose ("Grade Q") and free. Format characters
        reject outright; ANY non-ASCII character immediately beside a
        digit or Q rejects (confusables, fraction slashes, combining
        marks); a Q-bearing segment glued to an ASCII letter (FY2026
        Q1) rejects as a qualified designator.
        """

        # Reject invisible and control machinery outright: format
        # characters split designators; ASCII controls (NUL, ESC, DEL)
        # survive whitespace folding and split "Q2" into ignored
        # pieces. Ordinary \t\n\r are whitespace and fold to spaces.
        for ch in label:
            cat = unicodedata.category(ch)
            if cat == "Cf" or cat in ("Co", "Cs", "Cn"):
                return None
            if cat == "Cc" and ch not in "\t\n\r":
                return None
        folded = fold(label)
        n = len(folded)
        for i, ch in enumerate(folded):
            if ch in "0123456789Qq":
                for j in (i - 1, i + 1):
                    if 0 <= j < n and not folded[j].isascii():
                        return None
                    if 0 <= j < n and folded[j] == poison_mark:
                        return None

        # Segment the label: cluster-alphabet runs, with the prose rule
        # for letter-class members — a Roman-numeral letter (i/v/x) or a
        # Q whose immediate neighbor is an ASCII letter outside the
        # cluster alphabet belongs to a word ("value", "in", "Grade Q"?
        # — Q handles its own rule below), not a designator. Without
        # this, "2026 Q1 value" and the real G.19 label "2026 Q1 in Fed
        # G.19 table" would falsely reject on the 'v'/'i'.
        # Word-level Roman rule (round eight): an i/v/x participates
        # only when its entire maximal ASCII-letter run is Roman/Q
        # material — "vintage" and "via" are words even though they
        # open with Roman letters; "xiv" and "QIV" are designators.
        letter_run_ok = [False] * n
        i0 = 0
        while i0 < n:
            if folded[i0].isascii() and folded[i0].isalpha():
                j0 = i0
                while j0 < n and folded[j0].isascii() and folded[j0].isalpha():
                    j0 += 1
                run_is_roman = all(c in "IVXivxQq" for c in folded[i0:j0])
                for k in range(i0, j0):
                    letter_run_ok[k] = run_is_roman
                i0 = j0
            else:
                i0 += 1

        def is_member(i: int) -> bool:
            ch = folded[i]
            if ch not in cluster_chars:
                return False
            if ch in "IVXivx" and not letter_run_ok[i]:
                return False
            return True

        segments: list[tuple[int, int]] = []  # [start, end) spans
        i = 0
        while i < n:
            if is_member(i):
                j = i
                while j < n and is_member(j):
                    j += 1
                segments.append((i, j))
                i = j
            else:
                i += 1

        def gap_kind(a: int, b: int) -> str:
            """Classify the text between segments: 'chain' (pure
            separators), 'break' (contains an ASCII letter — prose
            boundary), or 'poison' (anything else, e.g. a fraction
            slash or symbol buffered by separators — content we cannot
            read, chaining the sides AND tainting the group)."""
            gap = folded[a:b]
            if all(c in cluster_seps for c in gap):
                return "chain"
            # Poison DOMINATES: the fold sentinel (raw non-ASCII
            # non-letter content) taints the gap even alongside prose —
            # "and ⁄" must not launder the slash. Letters of ANY script
            # are prose (bilingual labels, spaced confusables per the
            # round-eight ruling), and readable ASCII (commas,
            # semicolons) separates like a sentence does.
            if poison_mark in gap:
                return "poison"
            if any(c.isalpha() or (c.isascii() and c not in cluster_seps) for c in gap):
                return "break"
            return "poison"

        groups: list[list[tuple[int, int]]] = []
        poisoned: list[bool] = []
        for span in segments:
            if groups:
                kind = gap_kind(groups[-1][-1][1], span[0])
                if kind in ("chain", "poison"):
                    groups[-1].append(span)
                    if kind == "poison":
                        poisoned[-1] = True
                    continue
            groups.append([span])
            poisoned.append(False)

        tokens: set[str] = set()
        for group, group_poisoned in zip(groups, poisoned):
            text_parts = [folded[a:b] for a, b in group]
            has_q = any(("Q" in part or "q" in part) for part in text_parts)
            has_numeral = any(
                c in "0123456789IVXivx" for part in text_parts for c in part
            )
            if not (has_q and has_numeral):
                continue
            if group_poisoned:
                return None
            first_start = group[0][0]
            last_end = group[-1][1]
            before = folded[first_start - 1] if first_start > 0 else ""
            after = folded[last_end] if last_end < n else ""
            if (before.isascii() and before.isalpha()) or (
                after.isascii() and after.isalpha()
            ):
                return None
            # Greedy pairing: a segment that alone fullmatches a strict
            # token consumes itself; a year+quarter segment pair split
            # by exactly one space/hyphen consumes both; anything left
            # over — orphan numerals, years, Romans — rejects.
            idx = 0
            while idx < len(group):
                a1, b1 = group[idx]
                seg = folded[a1:b1]
                if strict_cluster.fullmatch(seg):
                    m = strict_cluster.fullmatch(seg)
                    year = m.group(1) or m.group(4)
                    quarter = m.group(2) or m.group(3)
                    tokens.add(f"{year}q{quarter}")
                    idx += 1
                    continue
                if idx + 1 < len(group):
                    a2, b2 = group[idx + 1]
                    if b1 + 1 == a2 and folded[b1] in " -":
                        joined = folded[a1:b2]
                        m = strict_cluster.fullmatch(joined)
                        if m:
                            year = m.group(1) or m.group(4)
                            quarter = m.group(2) or m.group(3)
                            tokens.add(f"{year}q{quarter}")
                            idx += 2
                            continue
                return None
            # idx loop consumed everything or rejected.
        return tokens

    def canonical_quarters(match_iter) -> set[str]:
        result = set()
        for m in match_iter:
            year = m.group(1) or m.group(4)
            quarter = m.group(2) or m.group(3)
            result.add(f"{year}q{quarter}")
        return result

    def mentions(key: str, label: str) -> bool:
        # Quarter keys never take the literal shortcut; the label is
        # read by the whitelist-only cluster grammar above and counts
        # only when it names exactly ONE distinct quarter equal to the
        # key's. Motivating case: the 2026-08-12 BEA ITA run fetched
        # the byte-exact official value labeled "2026 Q1" and was
        # refused against "2026-Q1" on hyphen-versus-space. Non-quarter
        # keys keep literal-substring semantics; the value check below
        # is unchanged.
        key_match = quarter_key.fullmatch(key.strip())
        if key_match is None:
            return key in label
        tokens = quarter_label_tokens(label)
        if tokens is None or len(tokens) != 1:
            return False
        return tokens == canonical_quarters([key_match])

    def canonical_period_mentions(key: str, period: Any) -> bool:
        identity = canonical_period_identity(period)
        if identity is None:
            return False
        period_type, period_value = identity
        stripped = key.strip()
        if period_type == "quarter":
            key_match = quarter_key.fullmatch(stripped)
            if key_match is None:
                return False
            year = key_match.group(1) or key_match.group(4)
            quarter = key_match.group(2) or key_match.group(3)
            return period_value == f"{year}-Q{quarter}"
        if period_type in {"month", "year", "fiscal_year", "week_ending"}:
            return period_value == stripped
        return False

    for key, expected_raw in anchors.items():
        try:
            expected = float(expected_raw)
        except (TypeError, ValueError):
            errors.append(f"anchor {key!r}: non-numeric anchor value {expected_raw!r}")
            continue
        tolerance = max(abs(expected) * 0.005, 0.05)
        mentioned = [
            entry
            for entry in history
            if isinstance(entry, dict)
            and (
                canonical_period_mentions(str(key), entry.get("period"))
                if "period" in entry
                else mentions(str(key), str(entry.get("label", "")))
            )
        ]
        if not mentioned:
            errors.append(
                f"anchor {key!r}: no historicalContext entry mentions this "
                "period — anchored periods must appear in the fetched base rate"
            )
            continue
        values = []
        for entry in mentioned:
            try:
                values.append(float(entry.get("value")))
            except (TypeError, ValueError):
                continue
        if not any(abs(value - expected) <= tolerance for value in values):
            errors.append(
                f"anchor {key!r}: history value(s) {values} contradict the "
                f"verified official value {expected} (tolerance {tolerance:g}) "
                "— wrong series, vintage, or source lineage"
            )
    return errors


def first_print_resolution_rule_errors(
    cell: dict[str, Any],
    target_context: dict[str, Any],
) -> list[str]:
    target_rule = str(target_context.get("resolutionRule") or "")
    if not is_strict_first_print_rule(target_rule):
        return []
    cell_rule = str(cell.get("resolutionRule") or "")
    target_lower = target_rule.lower()
    cell_lower = cell_rule.lower()
    forbidden_phrases = [
        "same release day",
        "same-day",
        "release-day grace",
        "corrected before release day ends",
        "unless cms corrects",
        "unless the agency corrects",
    ]
    errors = []
    for phrase in forbidden_phrases:
        if phrase in cell_lower and phrase not in target_lower:
            errors.append(
                "resolutionRule adds correction/grace exception not present "
                f"in target context: {phrase!r}"
            )
    return errors


def is_strict_first_print_rule(rule: str) -> bool:
    lower = rule.lower()
    return any(
        token in lower
        for token in [
            "first print",
            "first-print",
            "first publishes",
            "first published",
            "first-published",
            "original (o)",
        ]
    )


def attach_activity_log(
    cells: list[dict],
    refs: list[dict],
    meta: dict[str, Any],
    pre_submit_review: dict[str, Any] | None = None,
    *,
    force_model: bool = False,
) -> list[dict]:
    output = []
    for cell in cells:
        row = {
            **cell,
            "model": (
                meta.get("model")
                if force_model
                else cell.get("model", meta.get("model"))
            ),
            "activityLog": refs,
        }
        if pre_submit_review:
            row["preSubmitReview"] = pre_submit_review
        output.append(row)
    return output


def write_ts_module(
    cells_path: pathlib.Path,
    out_ts: pathlib.Path,
    const_name: str,
) -> None:
    completed = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "spawned_cells_to_ts.py"),
            str(out_ts),
            const_name,
            str(cells_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            "spawned_cells_to_ts.py failed:\n"
            f"stdout:\n{completed.stdout}\n\nstderr:\n{completed.stderr}"
        )


def mock_cell(series: str, period: str, run_at: str) -> dict[str, Any]:
    slug = f"{slugify(series)}-{slugify(period)}"
    country = "UK" if series.startswith(("ons.", "boe.")) else "US"
    resolution_date = (
        datetime.now(timezone.utc).date() + timedelta(days=90)
    ).isoformat()
    point = 5.1
    ci_low = 4.6
    ci_high = 5.8
    return {
        "slug": slug,
        "country": country,
        "type": "data",
        "title": f"{series} {period}",
        "question": (
            f"What will the first-print value of {series} be for {period}, "
            "as published by the official source?"
        ),
        "unit": "percent",
        "pointEstimate": point,
        "ciLow": ci_low,
        "ciHigh": ci_high,
        "confidence": 0.8,
        "resolutionDate": resolution_date,
        "resolutionSource": "Official statistical release",
        "resolutionSourceUrl": "https://www.ons.gov.uk/",
        "resolutionRule": (
            "Resolves to the first published official value for the target "
            "series and period; later revisions do not change the result."
        ),
        "dataPointId": f"{series}.{slugify(period)}.first_print",
        "historicalContext": [
            {
                "period": {"type": "month", "value": "2025-01"},
                "label": "2025-01",
                "value": 4.9,
            },
            {
                "period": {"type": "month", "value": "2025-02"},
                "label": "2025-02",
                "value": 5.0,
            },
            {
                "period": {"type": "month", "value": "2025-03"},
                "label": "2025-03",
                "value": 5.1,
            },
            {
                "period": {"type": "month", "value": "2025-04"},
                "label": "2025-04",
                "value": 5.0,
            },
            {
                "period": {"type": "month", "value": "2025-05"},
                "label": "2025-05",
                "value": 5.1,
            },
            {
                "period": {"type": "month", "value": "2025-06"},
                "label": "2025-06",
                "value": 5.2,
            },
        ],
        "drivers": ["recent momentum", "release volatility", "labour-market slack"],
        "sourceContext": [
            "https://www.ons.gov.uk/",
            "https://www.nomisweb.co.uk/home/release_dates.asp",
        ],
        "runAt": run_at,
        "reasoning": [
            {"kind": "heading", "text": "Mock thesis.analyst dry run"},
            {
                "kind": "text",
                "text": (
                    "Reference class base rate from the last 6 prints is 5.1, "
                    "with recent values clustered between 4.9 and 5.2."
                ),
            },
            {
                "kind": "tool",
                "tool": "official.lookup",
                "call": f"official.lookup(series='{series}', period='{period}')",
                "result": (
                    "{t_minus_6: 4.9, t_minus_5: 5.0, t_minus_4: 5.1, "
                    "t_minus_3: 5.0, t_minus_2: 5.1, t_minus_1: 5.2}"
                ),
            },
            {
                "kind": "tool",
                "tool": "calendar.lookup",
                "call": f"calendar.lookup(series='{series}', period='{period}')",
                "result": (
                    f"{{resolution_date: '{resolution_date}', first_print: true}}"
                ),
            },
            {
                "kind": "math",
                "text": (
                    "Point = recent center 5.1. Realized month-to-month "
                    "volatility sigma = 0.45; 80% interval = point ± 1.28 × "
                    "sigma → [4.6, 5.8]."
                ),
            },
            {
                "kind": "text",
                "text": (
                    "Outside the interval if hiring weakens abruptly or the "
                    "survey mean-reverts faster than the recent prints imply."
                ),
            },
            {"kind": "forecast", "point": point, "ciLow": ci_low, "ciHigh": ci_high},
        ],
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--series", required=True)
    parser.add_argument("--period", required=True)
    parser.add_argument("--conditional")
    parser.add_argument("--target-context-json")
    parser.add_argument("--strategy-selection", type=pathlib.Path)
    parser.add_argument("--strategy-ledger-jsonl", type=pathlib.Path)
    parser.add_argument("--ticket-id")
    parser.add_argument("--ticket-path")
    parser.add_argument("--ticket-nonce")
    parser.add_argument(
        "--prompt-mode", choices=["full", "fast", "ladder", "ladder_v2"], default="full"
    )
    parser.add_argument("--out-dir")
    parser.add_argument("--command")
    parser.add_argument("--codex-model")
    parser.add_argument("--codex-sandbox", default="read-only")
    parser.add_argument("--codex-reasoning-effort", default="low")
    parser.add_argument("--no-codex-search", action="store_true")
    parser.add_argument(
        "--codex-network",
        action="store_true",
        help=(
            "Enable outbound network inside the Codex sandbox "
            "(sandbox_workspace_write.network_access=true) so the agent can "
            "curl official public data endpoints that the hosted web-search "
            "tool cannot fetch. Requires --codex-sandbox workspace-write; "
            "the runner then guards the workspace and fails the run closed "
            "on any file mutation outside the expected agent outputs. The "
            "fast/full prompts gain a fetch-honesty note; ladder modes do "
            "not (dispatch-only CI lanes keep their sealed contracts)."
        ),
    )
    parser.add_argument("--pre-submit-review-command")
    parser.add_argument("--pre-submit-review-codex-model")
    parser.add_argument("--pre-submit-review-codex-search", action="store_true")
    parser.add_argument("--timeout-seconds", type=int, default=600)
    parser.add_argument("--response-file")
    parser.add_argument("--mock-cell", action="store_true")
    parser.add_argument("--print-prompt", action="store_true")
    parser.add_argument("--allow-existing-slug", action="store_true")
    parser.add_argument("--write-ts")
    parser.add_argument("--const-name", default="SPAWNED_FORECAST_CELLS")
    return parser.parse_args()


def parse_generation_ticket_context(
    args: argparse.Namespace,
) -> dict[str, str] | None:
    values = (args.ticket_id, args.ticket_path, args.ticket_nonce)
    present = [value is not None for value in values]
    if any(present) and not all(present):
        raise SystemExit(
            "ticket mode requires --ticket-id, --ticket-path, and "
            "--ticket-nonce together"
        )
    if not any(present):
        return None
    if args.response_file is not None:
        raise SystemExit("ticket mode refuses --response-file")
    if args.mock_cell:
        raise SystemExit("ticket mode refuses --mock-cell")
    if args.command is not None:
        raise SystemExit("ticket mode refuses --command")
    if args.pre_submit_review_command is not None:
        raise SystemExit("ticket mode refuses --pre-submit-review-command")
    if "THESIS_CODEX_IDLE_TIMEOUT_SECONDS" in os.environ:
        raise SystemExit(
            "ticket mode refuses THESIS_CODEX_IDLE_TIMEOUT_SECONDS because "
            "timeout policy is ticket-sealed"
        )
    codex_override = os.getenv("THESIS_CODEX_BIN")
    if codex_override and pathlib.Path(codex_override).name != "codex":
        raise SystemExit(
            "ticket mode refuses THESIS_CODEX_BIN unless its executable basename "
            "is codex"
        )
    if not args.codex_model and not args.print_prompt:
        raise SystemExit("ticket mode requires --codex-model")
    context = {
        "ticketId": args.ticket_id,
        "ticketPath": args.ticket_path,
        "nonce": args.ticket_nonce,
    }
    try:
        ticket_manifest_binding(context)
    except TicketError as exc:
        raise SystemExit(f"invalid generation ticket context: {exc}") from exc
    return context


def workspace_checkout_sha() -> str:
    """Return the immutable checkout commit recorded at harness start."""

    try:
        sha = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=ROOT,
            text=True,
            stderr=subprocess.PIPE,
        ).strip()
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip()
        raise RuntimeError(
            "cannot record workspace checkout SHA" + (f": {detail}" if detail else "")
        ) from exc
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise RuntimeError(f"workspace checkout SHA is not a commit: {sha!r}")
    return sha


def parse_target_context(value: str | None) -> dict[str, Any] | None:
    if not value:
        return None
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"Invalid --target-context-json: {exc}") from exc
    if not isinstance(parsed, dict):
        raise SystemExit("--target-context-json must be a JSON object")
    try:
        # Trusted-input gate: a context carrying numbers canonical
        # hashing cannot represent would crash custody in EVERY later
        # stage, including the failure paths. Committed registrations
        # cannot contain them (they are canonical-encoded at creation),
        # so this only fires on operator error — refuse before any run
        # artifacts exist.
        _reject_unencodable_numbers(parsed, "target context")
    except RuntimeError as exc:
        raise SystemExit(f"Invalid --target-context-json: {exc}") from exc
    return parsed


def parse_strategy_generation_context(
    args: argparse.Namespace,
    target: dict[str, Any] | None,
    *,
    run_started_at: str,
    generation_ticket: dict[str, str] | None,
) -> dict[str, Any] | None:
    selection_path = getattr(args, "strategy_selection", None)
    ledger_path = getattr(args, "strategy_ledger_jsonl", None)
    if selection_path is None and ledger_path is None:
        return None
    if selection_path is None or ledger_path is None:
        raise SystemExit("bounded strategy requires both selection and pinned ledger")
    if (
        generation_ticket is not None
        or not isinstance(target, dict)
        or args.command is not None
        or args.response_file is not None
        or args.mock_cell
        or args.pre_submit_review_command is not None
        or not args.codex_model
        or not args.pre_submit_review_codex_model
        or args.prompt_mode not in {"ladder", "ladder_v2"}
        or args.codex_sandbox != "read-only"
        or args.codex_network
        or args.no_codex_search
        or args.codex_reasoning_effort != "low"
    ):
        raise SystemExit(
            "bounded strategy requires the reviewed native Codex ladder lane"
        )
    from strategy_generation import authenticate_strategy_target

    try:
        return authenticate_strategy_target(
            root=ROOT,
            selection_path=selection_path,
            ledger_path=ledger_path,
            target=target,
            run_started_at=run_started_at,
            prompt_mode=args.prompt_mode,
        )
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        raise SystemExit(f"bounded strategy authentication failed: {exc}") from exc


def run_forecaster(
    args: argparse.Namespace,
    *,
    prompt: str,
    prompt_path: pathlib.Path,
    out_dir: pathlib.Path,
    prefix: str,
    announcement_url: str | None = None,
) -> dict[str, Any]:
    if args.codex_model:
        return run_codex_agent_command(
            prompt=prompt,
            timeout_seconds=args.timeout_seconds,
            model=args.codex_model,
            out_dir=out_dir,
            prefix=prefix,
            search=not args.no_codex_search,
            sandbox=args.codex_sandbox,
            reasoning_effort=args.codex_reasoning_effort,
            network=args.codex_network,
            announcement_url=announcement_url,
        )
    return run_agent_command(
        args.command,
        prompt,
        prompt_path,
        args.timeout_seconds,
    )


def run_pre_submit_reviewer(
    args: argparse.Namespace,
    *,
    prompt: str,
    prompt_path: pathlib.Path,
    out_dir: pathlib.Path,
) -> dict[str, Any]:
    if args.pre_submit_review_codex_model:
        return run_codex_agent_command(
            prompt=prompt,
            timeout_seconds=args.timeout_seconds,
            model=args.pre_submit_review_codex_model,
            out_dir=out_dir,
            prefix="pre_submit_review_",
            search=args.pre_submit_review_codex_search,
            sandbox=args.codex_sandbox,
            reasoning_effort=args.codex_reasoning_effort,
            network=args.codex_network,
        )
    return run_agent_command(
        args.pre_submit_review_command,
        prompt,
        prompt_path,
        args.timeout_seconds,
    )


def main() -> int:
    try:
        return _main()
    except UnsafeRunDirError as exc:
        # A stage left its run dir in a state the runner cannot put back, or
        # cannot fingerprint before the next stage.
        # A manifest, or any other write there, could go through what the
        # stage planted, so the run ends with no record. The batch sees a
        # failed run with no manifest and refuses it.
        print(f"run directory unsafe after agent stage: {exc}", file=sys.stderr)
        return 1
    except RunDirIOError as exc:
        # The runner cannot read or write its own run dir: a stage set file
        # flags or ACLs the guard does not fingerprint, or the disk is full.
        # Whatever was written stays; there is no manifest, so the batch
        # refuses the run as it does an unsafe one.
        print(f"run directory I/O failed: {exc}", file=sys.stderr)
        return 1


def _main() -> int:
    args = parse_args()
    generation_ticket = parse_generation_ticket_context(args)
    if args.codex_network:
        if args.codex_sandbox == "read-only":
            raise SystemExit(
                "--codex-network cannot work under the read-only sandbox "
                "(it denies all sockets, so curl exits 6 before any HTTP "
                "happens); pass --codex-sandbox workspace-write, which "
                "pairs the network grant with the runner's "
                "workspace-mutation guard"
            )
        if not args.codex_model and not args.print_prompt:
            raise SystemExit(
                "--codex-network only applies to --codex-model runs; "
                "--command agents run unsandboxed and already have network"
            )
    run_at = utc_now()
    checkout_sha = workspace_checkout_sha()
    target_context = parse_target_context(args.target_context_json)
    trusted_strategy_target = parse_strategy_generation_context(
        args,
        target_context,
        run_started_at=run_at,
        generation_ticket=generation_ticket,
    )
    announcement_url = (
        target_announcement_url(target_context)
        if generation_ticket is not None or trusted_strategy_target is not None
        else None
    )
    prompt, meta = build_run_prompt(
        args.series,
        args.period,
        args.conditional,
        args.prompt_mode,
        target_context,
        ticket=generation_ticket,
        network_tools=bool(args.codex_network),
        tool_evidence=bool(args.codex_model),
    )
    if args.print_prompt:
        print(prompt)
        return 0

    if (
        sum(
            bool(value)
            for value in [
                args.command,
                args.codex_model,
                args.response_file,
                args.mock_cell,
            ]
        )
        != 1
    ):
        raise SystemExit(
            "Choose exactly one of --command, --codex-model, --response-file, "
            "or --mock-cell"
        )
    review_sources = [
        args.pre_submit_review_command,
        args.pre_submit_review_codex_model,
    ]
    if sum(bool(value) for value in review_sources) > 1:
        raise SystemExit(
            "Choose at most one of --pre-submit-review-command or "
            "--pre-submit-review-codex-model"
        )
    if any(bool(value) for value in review_sources) and not (
        args.command or args.codex_model
    ):
        raise SystemExit(
            "Pre-submit review requires --command or --codex-model for the forecaster"
        )

    out_dir = (
        pathlib.Path(args.out_dir)
        if args.out_dir
        else default_out_dir(args.series, args.period, run_at)
    )
    refs: list[dict[str, Any]] = []
    refs.append(write_artifact(out_dir, "prompt", "prompt.md", prompt, run_at))

    command_result: dict[str, Any] | None = None
    review_status: str | None = None
    review_result: dict[str, Any] | None = None
    review_payload: dict[str, Any] | None = None
    draft_ref: dict[str, Any] | None = None
    review_ref: dict[str, Any] | None = None
    revision_prompt_ref: dict[str, Any] | None = None
    hygiene_guarded = False
    hygiene_mutations: list[str] = []

    def collect_hygiene(stage_result: dict[str, Any]) -> dict[str, Any]:
        nonlocal hygiene_guarded
        if generation_ticket is not None or trusted_strategy_target is not None:
            stage_result = enforce_ticket_codex_stream_binding(stage_result)
        if "workspaceMutations" in stage_result:
            hygiene_guarded = True
            hygiene_mutations.extend(stage_result["workspaceMutations"])
        return stage_result

    if args.command or args.codex_model:
        if args.pre_submit_review_command or args.pre_submit_review_codex_model:
            draft_result = collect_hygiene(
                run_forecaster(
                    args,
                    prompt=prompt,
                    prompt_path=out_dir / "prompt.md",
                    out_dir=out_dir,
                    prefix="draft_",
                    announcement_url=announcement_url,
                )
            )
            draft_ref = append_command_artifacts(
                refs,
                out_dir,
                prefix="draft_",
                command_result=draft_result,
                created_at=run_at,
                stdout_artifact_type="draft_forecast",
                generation_ticket=generation_ticket,
            )
            # A stage that failed or touched the workspace ends the flow: the
            # next stage would run on top of what it left.
            if draft_result["returnCode"] != 0 or draft_result.get(
                "workspaceMutations"
            ):
                review_status = "draft_failed"
                command_result = draft_result
                raw_response = draft_result["stdout"]
            else:
                review_prompt = build_pre_submit_review_prompt(
                    series=args.series,
                    period=args.period,
                    conditional=args.conditional,
                    target_context=target_context,
                    original_prompt=prompt,
                    draft_response=draft_result["stdout"],
                    prompt_mode=args.prompt_mode,
                )
                refs.append(
                    write_artifact(
                        out_dir,
                        "review_prompt",
                        "pre_submit_review_prompt.md",
                        review_prompt,
                        run_at,
                    )
                )
                review_result = collect_hygiene(
                    run_pre_submit_reviewer(
                        args,
                        prompt=review_prompt,
                        prompt_path=out_dir / "pre_submit_review_prompt.md",
                        out_dir=out_dir,
                    )
                )
                review_ref = append_command_artifacts(
                    refs,
                    out_dir,
                    prefix="pre_submit_review_",
                    command_result=review_result,
                    created_at=run_at,
                    stdout_artifact_type="pre_submit_review",
                    generation_ticket=generation_ticket,
                )
                review_payload = parse_review_payload(review_result["stdout"])
                if review_result["returnCode"] != 0 or review_result.get(
                    "workspaceMutations"
                ):
                    review_status = "review_failed"
                    command_result = review_result
                    raw_response = draft_result["stdout"]
                else:
                    revision_prompt = build_revision_prompt(
                        original_prompt=prompt,
                        draft_response=draft_result["stdout"],
                        review_response=review_result["stdout"],
                    )
                    revision_prompt_ref = write_artifact(
                        out_dir,
                        "revision_prompt",
                        "revision_prompt.md",
                        revision_prompt,
                        run_at,
                    )
                    refs.append(revision_prompt_ref)
                    command_result = collect_hygiene(
                        run_forecaster(
                            args,
                            prompt=revision_prompt,
                            prompt_path=out_dir / "revision_prompt.md",
                            out_dir=out_dir,
                            prefix="",
                            announcement_url=announcement_url,
                        )
                    )
                    append_command_artifacts(
                        refs,
                        out_dir,
                        prefix="",
                        command_result=command_result,
                        created_at=run_at,
                        generation_ticket=generation_ticket,
                    )
                    raw_response = command_result["stdout"]
                    review_status = (
                        "completed"
                        if command_result["returnCode"] == 0
                        else "revision_failed"
                    )
        else:
            command_result = collect_hygiene(
                run_forecaster(
                    args,
                    prompt=prompt,
                    prompt_path=out_dir / "prompt.md",
                    out_dir=out_dir,
                    prefix="",
                    announcement_url=announcement_url,
                )
            )
            append_command_artifacts(
                refs,
                out_dir,
                prefix="",
                command_result=command_result,
                created_at=run_at,
                generation_ticket=generation_ticket,
            )
            raw_response = command_result["stdout"]
        if command_result["returnCode"] != 0:
            print(
                f"agent command exited {command_result['returnCode']}", file=sys.stderr
            )
    elif args.response_file:
        raw_response = redact_response_text(
            pathlib.Path(args.response_file).read_text()
        )
        refs.append(
            write_artifact(
                out_dir,
                "command",
                "command.json",
                json.dumps(
                    {"backend": "response_file", "responseFile": args.response_file},
                    indent=2,
                ),
                run_at,
            )
        )
        refs.append(
            write_artifact(out_dir, "stdout", "stdout.txt", raw_response, run_at)
        )
        refs.append(write_artifact(out_dir, "stderr", "stderr.txt", "\n", run_at))
    else:
        raw_response = json.dumps(
            [mock_cell(args.series, args.period, run_at)], indent=2
        )
        refs.append(
            write_artifact(
                out_dir,
                "command",
                "command.json",
                json.dumps({"backend": "mock", "mockCell": True}, indent=2),
                run_at,
            )
        )
        refs.append(
            write_artifact(out_dir, "stdout", "stdout.txt", raw_response, run_at)
        )
        refs.append(write_artifact(out_dir, "stderr", "stderr.txt", "\n", run_at))

    runtime_meta = stamp_runtime_invocation(meta, command_result)
    workspace_hygiene = (
        {"guarded": True, "mutations": hygiene_mutations} if hygiene_guarded else None
    )

    def record_failure(phase: str, message: str) -> int:
        manifest = write_failure_manifest(
            out_dir,
            run_at,
            args,
            runtime_meta,
            refs,
            phase,
            message,
            command_result,
            target_context,
            checkout_sha=checkout_sha,
            generation_ticket=generation_ticket,
            workspace_hygiene=workspace_hygiene,
        )
        print(json.dumps(manifest, indent=2))
        return 1

    refs.append(
        write_artifact(
            out_dir, "raw_response", "raw_response.txt", raw_response, run_at
        )
    )

    failure = stage_failure(command_result, hygiene_mutations, review_status)
    if failure is not None:
        if failure[0] == "workspace_hygiene":
            print(
                "workspace hygiene: agent stage mutated the workspace "
                f"({len(hygiene_mutations)} violation(s)); failing the run",
                file=sys.stderr,
            )
        return record_failure(*failure)

    try:
        parsed_cells = extract_json_payload(raw_response)
    except ValueError as exc:
        return record_failure("parse", str(exc))
    if not parsed_cells:
        # An empty payload is not a forecast and not a refusal record —
        # letting it through produced a green manifest with zero cells.
        return record_failure("parse", "agent returned an empty cell payload")
    try:
        # Before parsed_cells.json becomes a custody artifact: canonical
        # hashing of JSON artifacts cannot represent oversized or
        # non-finite numbers, so a later rejection would crash the
        # failure path itself and leave no record.
        _reject_unencodable_numbers(parsed_cells, "cell payload")
    except RuntimeError as exc:
        return record_failure("parse", str(exc))
    parsed_path = out_dir / "parsed_cells.json"
    refs.append(
        write_artifact(
            out_dir,
            "parsed_cell",
            parsed_path.name,
            json.dumps(parsed_cells, indent=2),
            run_at,
        )
    )

    normalized_path = out_dir / "normalized_cells.json"
    try:
        normalize_cells(parsed_path, normalized_path)
        # Normalization coerces numeric strings ("1e309") into floats
        # the parse-time gate could not see; the parsed artifact holds
        # the original strings, so failing HERE still canonicalizes.
        for index, cell in enumerate(json.loads(read_run_bytes(normalized_path))):
            _reject_unencodable_numbers(cell, f"normalized cell {index}")
    except RuntimeError as exc:
        # The subprocess may have written the poisoned file before the
        # sweep rejected it; an unreferenced artifact fails the v2
        # directory inventory, so the failure record must not leave it.
        try:
            normalized_path.unlink(missing_ok=True)
        except OSError as unlink_exc:
            raise RunDirIOError(
                f"remove {normalized_path.name}: {unlink_exc}"
            ) from unlink_exc
        # A malformed cell (a JSON refusal object, a cell missing
        # historicalContext) must still leave a registration-bound
        # failure manifest — the uncaught path left no run record at
        # all, which blocked whole-wave publication ("result N lacks a
        # registration-bound manifest", the B1 rescue failure shape).
        return record_failure("normalize", str(exc))
    normalized_cells = json.loads(read_run_bytes(normalized_path))
    # The published runAt is the harness's SEAL time — captured here,
    # after the agent finished — never the agent's claim and never the
    # harness start time. Chronology verification requires the seal to
    # precede the observation, so a run that starts before a release and
    # finishes after it stamps late and classifies as violated instead
    # of sneaking in under its start time (cross-review finding X1).
    # Start time and any differing agent claim are kept for audit.
    sealed_at = utc_now()
    binding = registration_binding(target_context)
    try:
        materialized_distributions = seal_normalized_cells(
            normalized_cells,
            conditional=args.conditional,
            run_started_at=run_at,
            sealed_at=sealed_at,
            prompt_mode=args.prompt_mode,
            target_context=target_context,
        )
        # Post-coercion gate: sealing converts numeric strings with
        # float(), which yields infinity for "1e309" WITHOUT raising —
        # the poison then reaches derived distributions as NaN and
        # crashes custody hashing at the very end, past every failure
        # path. Reject sealed cells and materialized distributions here,
        # while the seal-failure inventory is still exactly satisfiable.
        for index, cell in enumerate(normalized_cells):
            _reject_unencodable_numbers(cell, f"sealed cell {index}")
        _reject_unencodable_numbers(
            materialized_distributions, "materialized distribution"
        )
    except (
        ValueError,
        TypeError,
        KeyError,
        RuntimeError,
        OverflowError,
    ) as exc:
        # Malformed cell values (a non-numeric pointEstimate, a numeric
        # slug) must still leave a registration-bound failure manifest —
        # the uncaught path left no run record and blocked whole-wave
        # publication. normalized_cells.json exists on disk at this
        # point, so reference it before sealing the failure inventory.
        refs.append(run_file_ref("normalized_cell", normalized_path, run_at))
        return record_failure("seal", f"{type(exc).__name__}: {exc}")
    write_run_bytes(
        normalized_path, (json.dumps(normalized_cells, indent=2) + "\n").encode()
    )
    refs.append(run_file_ref("normalized_cell", normalized_path, run_at))
    refs.append(
        write_artifact(
            out_dir,
            "run_distribution",
            "distribution.json",
            json.dumps(materialized_distributions, indent=2) + "\n",
            run_at,
        )
    )

    try:
        validation = validate_cells(
            normalized_cells,
            args.allow_existing_slug,
            target_context,
            args.prompt_mode,
            generation_ticket=generation_ticket,
            agent_version=runtime_meta.get("agentVersion"),
            checkout_sha=checkout_sha,
            series=args.series,
            target_period=args.period,
            trusted_strategy_target=trusted_strategy_target,
            strategy_run_dir=out_dir,
            strategy_run_relative=pathlib.PurePosixPath(repo_relative(out_dir)),
        )
    except (
        ValueError,
        TypeError,
        KeyError,
        RuntimeError,
        OverflowError,
    ) as exc:
        # Same guarantee as the normalize and seal guards: a cell that
        # crashes validation (rather than failing it) still leaves a
        # registration-bound failure manifest.
        return record_failure("validate", f"{type(exc).__name__}: {exc}")
    validation_ref = write_artifact(
        out_dir,
        "validation_report",
        "validation.json",
        json.dumps(validation, indent=2),
        run_at,
    )
    refs.append(validation_ref)

    pre_submit_review = (
        build_pre_submit_review_metadata(
            status=review_status or "not_requested",
            requested_at=run_at,
            review_result=review_result,
            review_payload=review_payload,
            draft_ref=draft_ref,
            review_ref=review_ref,
            revision_prompt_ref=revision_prompt_ref,
            normalized_cells=normalized_cells,
        )
        if args.pre_submit_review_command or args.pre_submit_review_codex_model
        else None
    )
    cells_with_activity = attach_activity_log(
        normalized_cells,
        refs,
        runtime_meta,
        pre_submit_review,
        force_model=generation_ticket is not None
        or trusted_strategy_target is not None,
    )
    cells_path = out_dir / "cells.with_activity.json"
    write_run_bytes(
        cells_path, (json.dumps(cells_with_activity, indent=2) + "\n").encode()
    )
    refs.append(run_file_ref("cells_with_activity", cells_path, run_at))

    manifest = {
        "schemaVersion": "thesis_analyst_run_manifest_v1",
        "createdAt": run_at,
        "runStartedAt": run_at,
        "sealedAt": sealed_at,
        "series": args.series,
        "period": args.period,
        "conditional": args.conditional,
        "targetContext": target_context,
        **binding,
        "promptMode": args.prompt_mode,
        "agent": runtime_meta,
        "preSubmitReview": pre_submit_review,
        **(
            {"workspaceHygiene": workspace_hygiene}
            if workspace_hygiene is not None
            else {}
        ),
        # Every other way a run can fail was recorded before parsing (see
        # stage_failure), so a run that seals cells has exactly its
        # validation status. The publisher replays the validator on sealed
        # cells and refuses the whole batch when the two disagree.
        "ok": validation["ok"],
        "cellsPath": repo_relative(cells_path),
        "artifacts": refs,
        "validation": validation,
    }
    manifest = finalize_manifest(
        out_dir,
        run_at,
        manifest,
        refs,
        checkout_sha=checkout_sha,
        generation_ticket=generation_ticket,
    )

    if args.write_ts and manifest["ok"]:
        write_ts_module(cells_path, pathlib.Path(args.write_ts), args.const_name)

    print(json.dumps(manifest, indent=2))
    return 0 if manifest["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
