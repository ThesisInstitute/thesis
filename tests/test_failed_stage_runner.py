"""A run that fails for any reason other than cell validation is a failed
trace the publisher retains.

The publisher replays the cell validator on every sealed cells payload and
refuses the whole batch when the replay disagrees with the run's status
("validator status mismatch"). A run whose stage failed (nonzero exit,
timeout, ticket stream-binding refusal, tool evidence, workspace mutation)
used to seal ok:false beside cells that validate, so one such run refused
every other forecast in its batch. These tests run the real runner, custody,
and publisher on each such failure, check the invariants over every
stage-outcome combination, and check that custody refuses forged records.
"""

from __future__ import annotations

import errno
import json
import os
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import run_thesis_analyst as runner  # noqa: E402
from verify_custody import CustodyError, verify_run  # noqa: E402

from tests.test_thesis_analyst_runner import (  # noqa: E402
    generation_ticket_context,
    review_test_cell,
    write_fake_codex,
)

RUNNER = ROOT / "scripts/run_thesis_analyst.py"
RUN_RELATIVE = "records/thesis-analyst/2030-01-10/2030-01-10t12-00-00z-failed-stage"
VALID_CELL = review_test_cell(point=5.2, ci_low=4.6, ci_high=5.9)
# Parses, normalizes and seals, then fails trace-depth validation.
SHALLOW_CELL = {**VALID_CELL, "reasoning": VALID_CELL["reasoning"][:2]}
OUTPUTS = {
    "valid": json.dumps(VALID_CELL),
    "invalid": json.dumps(SHALLOW_CELL),
    "unparseable": "No forecast today.",
}
REVIEW = json.dumps(
    {
        "summary": "Publishable as drafted.",
        "requiredFixes": [],
        "optionalSuggestions": [],
    }
)
POST_PARSE_ARTIFACTS = (
    "parsed_cells.json",
    "normalized_cells.json",
    "distribution.json",
    "validation.json",
    "cells.with_activity.json",
)
STAGE_PREFIXES = ("draft_", "pre_submit_review_", "")


def _command(tmp_path: Path, name: str, *, text: str, exit_code: int = 0, **kw) -> str:
    """A fake agent command. It prints ``revision_text`` and exits
    ``revision_exit`` when given the revision prompt, and can hang after
    printing so the runner's timeout fires."""

    script = tmp_path / f"{name}.py"
    script.write_text(
        "\n".join(
            [
                "import sys, time",
                "revision = 'Pre-submit review loop' in sys.stdin.read()",
                f"print({kw.get('revision_text', text)!r} if revision else {text!r},"
                " flush=True)",
                f"if {kw.get('hang', False)!r}:",
                "    time.sleep(30)",
                f"sys.exit({kw.get('revision_exit', exit_code)} if revision"
                f" else {exit_code})",
            ]
        )
        + "\n"
    )
    return f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}"


def _codex_env(tmp_path: Path, extra_lines: list[str]) -> dict[str, str]:
    auth = tmp_path / "auth"
    auth.mkdir(exist_ok=True)
    (auth / "auth.json").write_text("{}\n")
    codex = tmp_path / "codex"
    write_fake_codex(codex, VALID_CELL, extra_lines=extra_lines)
    return {"THESIS_CODEX_BIN": str(codex), "CODEX_HOME": str(auth)}


def _run(
    out_dir: Path,
    args: list[str],
    env: dict[str, str] | None = None,
    timeout: int = 300,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            sys.executable,
            str(RUNNER),
            "--series",
            "test.codex_rate",
            "--period",
            "2030-01",
            *args,
            "--out-dir",
            str(out_dir),
        ],
        cwd=ROOT,
        env={**os.environ, **(env or {})},
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _publish_one(monkeypatch, staged: Path, manifest: dict[str, Any], ok: bool):
    """Run the real publisher validation on a one-result batch.

    Registration binding and the repo-relative file inventory need a
    registered target and repo-relative artifact paths (these runs live
    outside the checkout); custody and the validator replay stay real.
    """

    import docket_publication

    batch_relative = "records/thesis-analyst/batches/2030-01-10/run.json"
    batch_path = staged / batch_relative
    batch_path.parent.mkdir(parents=True, exist_ok=True)
    batch_path.write_text(
        json.dumps(
            {
                "schemaVersion": "thesis_batch_manifest_v1",
                "promptMode": manifest["promptMode"],
                "startedAt": "2030-01-10T12:00:00Z",
                "finishedAt": "2030-01-10T12:02:00Z",
                "results": [
                    {
                        "ok": ok,
                        "cellsPath": manifest["cellsPath"],
                        "manifestPath": f"{RUN_RELATIVE}/manifest.json",
                        "target": {},
                        "startedAt": "2030-01-10T12:00:00Z",
                        "finishedAt": "2030-01-10T12:01:00Z",
                    }
                ],
            }
        )
        + "\n"
    )
    monkeypatch.setattr(
        docket_publication, "validate_run_file_inventory", lambda *_args: None
    )
    monkeypatch.setattr(
        docket_publication, "validate_run_binding", lambda *_args, **_kwargs: None
    )
    docket_publication.validate_cells(staged, batch_relative)


def _publisher_replay_ok(out_dir: Path, manifest: dict[str, Any]) -> bool:
    """What the publisher's validator replay says about a sealed payload,
    called with the arguments docket_publication.validate_cells passes."""

    cells = json.loads((out_dir / "cells.with_activity.json").read_text())
    agent = manifest.get("agent") or {}
    report = runner.validate_cells(
        cells,
        target_context=manifest.get("targetContext") or {},
        prompt_mode=manifest["promptMode"],
        generation_ticket=manifest.get("generationTicket"),
        agent_version=agent.get("agentVersion"),
        checkout_sha=manifest.get("checkoutSha"),
        series=manifest.get("series"),
        target_period=manifest.get("period"),
        history_registry_root=ROOT,
    )
    return bool(report["ok"])


# --- End to end: each failure is a failed trace the publisher retains -------

PROBE = f"hygiene-probe-{uuid.uuid4().hex}.txt"
# 100 levels of this name is a path longer than PATH_MAX on Linux and macOS.
DEEP = "d" * 60


def _hygiene_case(*lines: str) -> dict[str, Any]:
    return {
        "codex": list(lines),
        "args": ["--codex-model", "test-model", "--codex-sandbox", "workspace-write"],
        "phase": "workspace_hygiene",
    }


CASES: dict[str, dict[str, Any]] = {
    "codex-exits-nonzero-after-output": {
        "codex": [
            "import atexit, os",
            "atexit.register(lambda: (sys.stdout.flush(), os._exit(3)))",
        ],
        "args": ["--codex-model", "test-model"],
        "phase": "command",
        "message": "agent command exited 3",
    },
    "ticket-stream-binding-refused": {
        # The -o last message holds valid cells; the stream ends on another
        # message, so ticket mode refuses the stage.
        "codex": [
            "import atexit",
            "atexit.register(lambda: print(json.dumps({'type': 'item.completed',"
            " 'item': {'type': 'agent_message', 'text': 'a later message'}})))",
        ],
        "args": ["--codex-model", "test-model", "--ticket"],
        "phase": "command",
        "message": "agent command exited 1: ticket mode refused successful Codex "
        "stage because raw JSONL and the codex_last_message artifact disagree",
    },
    "command-exits-nonzero-after-output": {
        "forecaster": {"exit_code": 2},
        "phase": "command",
        "message": "agent command exited 2",
    },
    "command-times-out-after-output": {
        "forecaster": {"hang": True},
        "args": ["--timeout-seconds", "2"],
        "phase": "command",
        "message": "agent command exited 124 after timing out",
    },
    "draft-fails-after-output": {
        "forecaster": {"exit_code": 2},
        "reviewer": 0,
        "phase": "command",
        "message": "draft forecaster exited 2",
    },
    "reviewer-fails": {
        "forecaster": {},
        "reviewer": 1,
        "phase": "command",
        "message": "pre-submit reviewer exited 1",
    },
    "revision-fails-after-output": {
        "forecaster": {"revision_exit": 4},
        "reviewer": 0,
        "phase": "command",
        "message": "revision forecaster exited 4",
    },
    "workspace-tree-mutated": _hygiene_case(
        f"pathlib.Path({str(ROOT / PROBE)!r}).write_text('agent wrote this')"
    ),
    "run-dir-file-planted": _hygiene_case(
        "(last_message.parent / 'planted.txt').write_text('agent wrote this')"
    ),
    "run-dir-artifact-tampered": _hygiene_case(
        "prompt_md = last_message.parent / 'prompt.md'",
        "prompt_md.write_text(prompt_md.read_text() + 'tampered')",
    ),
    "run-dir-artifact-made-executable": _hygiene_case(
        "(last_message.parent / 'prompt.md').chmod(0o755)",
    ),
    "run-dir-locked-down": _hygiene_case(
        # A directory the runner cannot list, inside a run dir it cannot
        # write, both left behind once the agent's last message is written.
        "import atexit",
        "junk = last_message.parent / 'junk'",
        "junk.mkdir()",
        "(junk / 'inner.txt').write_text('x')",
        "junk.chmod(0)",
        "atexit.register(lambda: last_message.parent.chmod(0o555))",
    ),
    "run-dir-removed": _hygiene_case(
        # The whole run dir, last message included, gone once the stage ends:
        # a guard violation, not a missing codex CLI.
        "import atexit, shutil",
        "atexit.register(lambda: shutil.rmtree(last_message.parent))",
    ),
    "run-dir-link-planted-under-artifact-name": _hygiene_case(
        # A link where the runner will write stdout.txt: without the guard
        # putting the run dir back, the runner writes through it.
        "outside = last_message.parent.parents[4] / 'outside.txt'",
        "(last_message.parent / 'stdout.txt').symlink_to(outside)",
    ),
    "plant-then-exit-nonzero": _hygiene_case(
        # Both a mutation and a failed exit: the mutation is what is recorded.
        "(last_message.parent / 'planted.txt').write_text('agent wrote this')",
        "import atexit, os",
        "atexit.register(lambda: (sys.stdout.flush(), os._exit(3)))",
    ),
    "reviewed-draft-mutates": {
        # The flow stops at the stage that mutated: the reviewer never runs on
        # top of what the draft left.
        **_hygiene_case(
            "(last_message.parent / 'planted.txt').write_text('agent wrote this')"
        ),
        "reviewer": 0,
        "absent": [
            "pre_submit_review_prompt.md",
            "pre_submit_review_command.json",
            "command.json",
        ],
    },
    "run-dir-replaced-by-link": {
        # The run dir becomes a link to a directory outside it. The guard
        # rebuilds a real run dir and never writes or removes through the link.
        **_hygiene_case(
            "import atexit, shutil",
            "sibling = last_message.parent.parents[4] / 'sibling'",
            "def swap():",
            "    sibling.mkdir()",
            "    (sibling / 'keep.txt').write_text('untouched')",
            "    shutil.rmtree(last_message.parent)",
            "    last_message.parent.symlink_to(sibling)",
            "atexit.register(swap)",
        ),
        "mutation": "run directory replaced or removed during agent stage",
        "sibling": ["keep.txt"],
    },
    "last-message-not-plain": {
        # A stage output the runner could not rewrite as its own is not kept.
        **_hygiene_case(
            "import atexit",
            "atexit.register(lambda: last_message.chmod(0o500))",
        ),
        "mutation": "stage output is not a plain readable file after agent stage: "
        "codex_last_message.txt",
    },
    "capture-files-deleted-beside-a-link": {
        # The stage removes the runner's stdout/stderr captures (TMPDIR is
        # writable to it) and plants a link: the guard still runs.
        **_hygiene_case(
            "import os",
            "def capture_path(fd):",
            "    proc = f'/proc/self/fd/{fd}'",
            "    if os.path.exists(proc):",
            "        return os.readlink(proc)",
            "    import fcntl",
            "    return fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))"
            ".split(b'\\0')[0].decode()",
            "for fd in (1, 2):",
            "    os.unlink(capture_path(fd))",
            "outside = last_message.parent.parents[4] / 'outside.txt'",
            "(last_message.parent / 'stdout.txt').symlink_to(outside)",
        ),
        "mutation": "unexpected file created in run dir during agent stage: stdout.txt",
    },
    "run-dir-chain-past-path-max": {
        # Deeper than any path the runner could name: it is removed through
        # descriptors, not paths, so the rebuild still completes.
        **_hygiene_case(
            "import os",
            "fd = os.open(last_message.parent, os.O_RDONLY)",
            "for _ in range(100):",
            f"    os.mkdir({DEEP!r}, dir_fd=fd)",
            f"    child = os.open({DEEP!r}, os.O_RDONLY, dir_fd=fd)",
            "    os.close(fd)",
            "    fd = child",
            "os.close(fd)",
        ),
        "mutation": f"unexpected file created in run dir during agent stage: {DEEP}",
    },
}


@pytest.mark.parametrize("name", sorted(CASES))
def test_failed_stage_is_a_failed_trace_the_publisher_retains(
    tmp_path, monkeypatch, name
):
    case = CASES[name]
    staged = tmp_path / "staged"
    out_dir = staged / RUN_RELATIVE
    outside = tmp_path / "outside.txt"
    outside.write_text("untouched\n")
    args = list(case.get("args", []))
    env = _codex_env(tmp_path, case["codex"]) if "codex" in case else None
    if "--ticket" in args:
        ticket = generation_ticket_context()
        args.remove("--ticket")
        args += ["--ticket-id", ticket["ticketId"], "--ticket-path"]
        args += [ticket["ticketPath"], "--ticket-nonce", ticket["nonce"]]
    if "forecaster" in case:
        forecaster = case["forecaster"]
        args += [
            "--command",
            _command(tmp_path, "agent", text=OUTPUTS["valid"], **forecaster),
        ]
    if "reviewer" in case:
        args += [
            "--pre-submit-review-command",
            _command(tmp_path, "reviewer", text=REVIEW, exit_code=case["reviewer"]),
        ]
    try:
        completed = _run(out_dir, args, env)
    finally:
        (ROOT / PROBE).unlink(missing_ok=True)
    assert completed.returncode == 1, completed.stderr[-2000:]

    manifest = json.loads((out_dir / "manifest.json").read_text())
    assert manifest["ok"] is False
    assert manifest["cellsPath"] is None
    assert manifest["validation"] is None
    error = manifest["error"]
    assert error["phase"] == case["phase"]
    if case["phase"] == "workspace_hygiene":
        mutations = manifest["workspaceHygiene"]["mutations"]
        assert mutations
        assert error["message"] == (
            f"agent stage mutated the workspace ({len(mutations)} violation(s)): "
            f"{mutations[0]}"
        )
        assert case.get("mutation", mutations[0]) in mutations
    else:
        assert error["message"] == case["message"]
    # The stage's output survives as the raw response, cells and all; nothing
    # downstream of parsing is sealed.
    raw = (out_dir / "raw_response.txt").read_text()
    assert runner.extract_json_payload(raw) == [VALID_CELL]
    for artifact in POST_PARSE_ARTIFACTS:
        assert not (out_dir / artifact).exists(), artifact
    # The run dir is exactly what the runner wrote: the agent's plants are
    # gone, its edits undone, and nothing was written through a link.
    assert out_dir.is_dir() and not out_dir.is_symlink()
    assert not (out_dir / "planted.txt").exists()
    assert not (out_dir / DEEP).exists()
    assert not (out_dir / "prompt.md").read_text().endswith("tampered")
    assert not os.access(out_dir / "prompt.md", os.X_OK)
    assert not (out_dir / "stdout.txt").is_symlink()
    assert outside.read_text() == "untouched\n"
    # Nothing of the stage's tree is left beside the run dir either.
    assert not [name for name in os.listdir(out_dir.parent) if ".stage-" in name]
    for name in case.get("absent", []):
        assert not (out_dir / name).exists(), name
    if "sibling" in case:
        sibling = tmp_path / "sibling"
        assert sorted(os.listdir(sibling)) == case["sibling"]
        assert (sibling / "keep.txt").read_text() == "untouched"

    verification = verify_run(out_dir)
    assert verification.inventory_status == "complete"
    assert verification.run_succeeded is False
    assert not verification.headline_eligible
    _publish_one(monkeypatch, staged, manifest, ok=False)


@pytest.mark.parametrize("target", ["elsewhere", "moved"])
def test_run_dir_whose_path_changed_ends_with_no_record(tmp_path, target):
    """The stage swaps the run dir's parent for a link: elsewhere, or back to
    the directory it just moved, which the guard still holds. Either way the
    path no longer runs through the entries it did before the stage, so the
    runner writes nothing more anywhere and exits 1 with no manifest."""

    out_dir = tmp_path / "day" / "run"
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "run").mkdir(parents=True)
    (elsewhere / "run" / "keep.txt").write_text("untouched")
    link_target = elsewhere if target == "elsewhere" else tmp_path / "moved"
    env = _codex_env(
        tmp_path,
        [
            "import atexit",
            "day = last_message.parent.parent",
            "def swap():",
            "    day.rename(day.with_name('moved'))",
            f"    day.symlink_to({str(link_target)!r})",
            "atexit.register(swap)",
        ],
    )
    args = ["--codex-model", "test-model", "--codex-sandbox", "workspace-write"]
    completed = _run(out_dir, args, env)

    assert completed.returncode == 1
    assert (
        "run directory unsafe after agent stage: the path to the run directory "
        "changed during the stage"
    ) in completed.stderr
    assert sorted(os.listdir(elsewhere / "run")) == ["keep.txt"]
    assert (elsewhere / "run" / "keep.txt").read_text() == "untouched"
    moved = tmp_path / "moved" / "run"
    assert (moved / "prompt.md").is_file()
    for name in ("manifest.json", "error.json", "command.json", "raw_response.txt"):
        assert not (moved / name).exists(), name


def _lexical_chain(path: Path) -> list[tuple[int, int, int]]:
    """What the guard recorded at 77d903ef: lstat of each component of the
    abspath'd text."""
    absolute = Path(os.path.abspath(path))
    return [
        (info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode))
        for info in map(os.lstat, (*reversed(absolute.parents), absolute))
    ]


@pytest.mark.parametrize("relative", [False, True], ids=["absolute", "relative"])
def test_guard_follows_a_link_then_dotdot_as_open_does(tmp_path, monkeypatch, relative):
    """open() takes ".." after a link from the directory the link led to,
    where os.path.abspath would cancel the pair in the text and look for a
    directory that need not exist. The guard must fingerprint the run dir
    open() reaches, and find nothing changed after a stage that did
    nothing."""

    monkeypatch.setattr(runner, "git_porcelain_lines", lambda _out_dir: [])
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "a" / "runs" / "run").mkdir(parents=True)
    (tmp_path / "a" / "runs" / "run" / "prompt.md").write_text("p")
    (tmp_path / "link").symlink_to("a/b")
    out_dir = tmp_path / "link" / ".." / "runs" / "run"
    if relative:
        monkeypatch.chdir(tmp_path)
        out_dir = Path("link/../runs/run")
    assert not (tmp_path / "runs").exists()

    pre = runner.workspace_guard_snapshot(out_dir)
    try:
        assert pre["parentId"] == runner._identity(os.stat(tmp_path / "a" / "runs"))
        assert runner.workspace_guard_violations(pre, out_dir, {ALLOWED}) == []
    finally:
        runner.close_workspace_guard(pre)


def test_guard_sees_an_entry_replaced_behind_a_link_that_was_already_there(
    tmp_path, monkeypatch
):
    """The run dir's path runs through a link that was there before the
    stage. The stage moves the directory that link names and puts a link to
    it in its place. Every component of the path's text, and the parent
    itself, lstat as before, but the path now runs through a link the stage
    made, so the guard must see the change and refuse to rebuild."""

    monkeypatch.setattr(runner, "git_porcelain_lines", lambda _out_dir: [])
    real = tmp_path / "real"
    (real / "day" / "run").mkdir(parents=True)
    (real / "day" / "run" / "prompt.md").write_text("p")
    alias = tmp_path / "alias"
    alias.symlink_to(real)
    out_dir = alias / "day" / "run"
    lexical = _lexical_chain(out_dir.parent)

    pre = runner.workspace_guard_snapshot(out_dir)
    try:
        real.rename(tmp_path / "real2")
        real.symlink_to(tmp_path / "real2")
        assert _lexical_chain(out_dir.parent) == lexical
        assert runner._identity(os.stat(out_dir.parent)) == pre["parentId"]

        violations = runner.workspace_guard_violations(pre, out_dir, {ALLOWED})
        assert violations == ["run directory's path changed during agent stage"]
        with pytest.raises(runner.UnsafeRunDirError) as raised:
            runner.restore_run_dir(pre, out_dir, {ALLOWED})
        assert str(raised.value) == (
            "the path to the run directory changed during the stage"
        )
    finally:
        runner.close_workspace_guard(pre)
    assert sorted(os.listdir(tmp_path / "real2" / "day" / "run")) == ["prompt.md"]


def _shapes(tmp_path: Path) -> dict[str, Path]:
    (tmp_path / "a" / "b" / "c").mkdir(parents=True)
    (tmp_path / "abs").symlink_to(tmp_path / "a")
    (tmp_path / "a" / "b" / "rel").symlink_to("c")
    (tmp_path / "a" / "b" / "up").symlink_to("../b")
    (tmp_path / "chain").symlink_to("abs")
    (tmp_path / "a" / "d").mkdir()
    (tmp_path / "x").symlink_to(tmp_path / "a" / "b")
    return {
        "plain": tmp_path / "a" / "b" / "c",
        "absolute link": tmp_path / "abs" / "b" / "c",
        "relative link": tmp_path / "a" / "b" / "rel",
        "link then dotdot": tmp_path / "a" / "b" / "rel" / ".." / "c",
        "link to dotdot": tmp_path / "a" / "b" / "up" / "c",
        "link to link": tmp_path / "chain" / "b" / "c" / ".",
        "dotdot past a link": tmp_path / "abs" / ".." / "a" / "b",
        # abspath() would drop "x/..", reaching tmp/d, which does not exist.
        "dotdot after a link, lexically absent": tmp_path / "x" / ".." / "d",
        "system tmp": Path("/tmp"),
    }


def test_the_guard_walk_ends_where_open_does(tmp_path):
    """Whatever the shape of the path, the walk ends in the directory open()
    reaches, which is what lets the guard hold it to the descriptor it
    opened."""

    shapes = _shapes(tmp_path)
    assert not os.path.exists(
        os.path.abspath(shapes["dotdot after a link, lexically absent"])
    )
    for name, path in shapes.items():
        chain, end = runner._path_chain(path)
        assert end == runner._identity(os.stat(path)), name
        assert chain[0][0] == "/", name
        assert chain == runner._path_chain(path)[0], name


def test_the_guard_refuses_a_walk_that_ends_elsewhere(tmp_path, monkeypatch):
    """If the walk and the open that holds the parent disagree, the guard
    has no path it can hold the stage to, and the run ends unsafe before
    the stage starts."""

    out_dir = tmp_path / "day" / "run"
    out_dir.mkdir(parents=True)
    real_walk = runner._path_chain
    monkeypatch.setattr(
        runner, "_path_chain", lambda path: (real_walk(path)[0], (0, 0))
    )
    open_before = sorted(os.listdir("/dev/fd"))
    with pytest.raises(runner.UnsafeRunDirError) as raised:
        runner.workspace_guard_snapshot(out_dir)
    assert sorted(os.listdir("/dev/fd")) == open_before
    assert str(raised.value) == (
        "run directory's path does not lead to the directory the guard opened: "
        f"{out_dir}"
    )


def test_the_guard_walk_refuses_a_link_loop(tmp_path):
    (tmp_path / "loop").symlink_to("loop")
    with pytest.raises(OSError) as raised:
        runner._path_chain(tmp_path / "loop" / "x")
    assert raised.value.errno == errno.ELOOP


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens any directory")
def test_stage_that_takes_read_permission_from_the_parent_ends_with_no_record(
    tmp_path,
):
    """The draft stage takes read permission from the run dir's parent. The
    guard cannot fingerprint the run dir before the revision stage, so the
    run ends with no record, as for an unsafe run dir, not a traceback."""

    day = tmp_path / "day"
    out_dir = day / "run"
    env = _codex_env(
        tmp_path,
        [
            "import atexit, os",
            "if last_message.name.startswith('draft_'):",
            "    atexit.register(os.chmod, last_message.parent.parent, 0o300)",
        ],
    )
    args = [
        "--codex-model",
        "test-model",
        "--codex-sandbox",
        "workspace-write",
        "--pre-submit-review-command",
        _command(tmp_path, "reviewer", text=REVIEW),
    ]
    try:
        completed = _run(out_dir, args, env)
    finally:
        if day.exists():
            day.chmod(0o755)

    assert completed.returncode == 1
    assert (
        "run directory unsafe after agent stage: run directory could not be "
        "fingerprinted before agent stage: "
    ) in completed.stderr
    assert "Traceback" not in completed.stderr
    assert (out_dir / "draft_command.json").is_file()
    assert not (out_dir / "manifest.json").exists()


# Agent output Python's decoder cannot take, or nested past the runner's depth
# limit. Each case but the 300-deep object used to crash the runner before it
# wrote a record, which refused the whole batch; that one decoded and failed
# at normalize. Each is now a recorded parse failure.
# name: (codex lines, or None for a --command run; a Python expression for
# the --command agent's output; the message prefixes it may record)
UNDECODABLE: dict[str, tuple[list[str] | None, str, tuple[str, ...]]] = {
    "bare-integer-past-digit-limit": (
        None,
        "'1' * 5000",
        ("No JSON object or array found in agent output",),
    ),
    "integer-past-digit-limit-in-array": (
        None,
        "'[' + '1' * 5000 + ']'",
        ("agent output holds JSON the decoder cannot represent: ",),
    ),
    "array-nested-past-the-decoder": (
        None,
        "'[' * 1_000_000 + ']' * 1_000_000",
        (
            "agent output nests JSON too deeply to decode",
            # An interpreter whose decoder takes it still bounds the depth.
            f"agent output nests JSON more than {runner.AGENT_JSON_MAX_DEPTH} "
            "levels deep",
        ),
    ),
    "object-nested-past-the-depth-limit": (
        None,
        "'{\"a\":' * 300 + '1' + '}' * 300",
        (
            f"agent output nests JSON more than {runner.AGENT_JSON_MAX_DEPTH} "
            "levels deep",
        ),
    ),
    "codex-last-message-integer-past-digit-limit": (
        ["text = '1' * 5000"],
        "",
        ("No JSON object or array found in agent output",),
    ),
}


@pytest.mark.parametrize("name", sorted(UNDECODABLE))
def test_undecodable_agent_output_is_a_parse_failure_the_publisher_retains(
    tmp_path, monkeypatch, name
):
    codex_lines, output, messages = UNDECODABLE[name]
    staged = tmp_path / "staged"
    out_dir = staged / RUN_RELATIVE
    if codex_lines is None:
        agent = tmp_path / "agent.py"
        agent.write_text(
            f"import sys\nsys.stdin.read()\nsys.stdout.write({output} + '\\n')\n"
        )
        args = ["--command", f"{shlex.quote(sys.executable)} {shlex.quote(str(agent))}"]
        env = None
    else:
        args = ["--codex-model", "test-model"]
        env = _codex_env(tmp_path, codex_lines)
    completed = _run(out_dir, args, env)
    assert completed.returncode == 1, completed.stderr[-2000:]

    manifest = json.loads((out_dir / "manifest.json").read_text())
    assert manifest["ok"] is False
    assert manifest["cellsPath"] is None
    assert manifest["error"]["phase"] == "parse"
    assert manifest["error"]["message"].startswith(messages), manifest["error"]
    assert (out_dir / "raw_response.txt").stat().st_size > 0
    verification = verify_run(out_dir)
    assert verification.inventory_status == "complete"
    assert verification.run_succeeded is False
    _publish_one(monkeypatch, staged, manifest, ok=False)


def test_codex_event_the_decoder_cannot_represent_is_a_command_failure(
    tmp_path, monkeypatch
):
    """Codex copies model-written MCP tool arguments into its events
    verbatim, so an integer past Python's digit limit can reach the event
    stream. The stage fails, as before redaction learned to pass the line,
    rather than crash with no record, and the stream custody would decode
    again is not kept."""

    digits = "1" * 5000
    event = (
        '{"type": "item.started", "item": {"id": "call-1", "type": '
        '"mcp_tool_call", "server": "thesis_tool_evidence", "tool": "calculate", '
        '"arguments": {"inputs": {"a": ' + digits + '}}, "status": "in_progress"}}'
    )
    staged = tmp_path / "staged"
    out_dir = staged / RUN_RELATIVE
    env = _codex_env(tmp_path, [f"print({event!r}, flush=True)"])
    completed = _run(out_dir, ["--codex-model", "test-model"], env)
    assert completed.returncode == 1, completed.stderr[-2000:]
    assert "Traceback" not in completed.stderr

    manifest = json.loads((out_dir / "manifest.json").read_text())
    assert manifest["ok"] is False
    assert manifest["cellsPath"] is None
    assert manifest["error"]["phase"] == "command"
    assert manifest["error"]["message"] == "agent command exited 1"
    assert json.loads((out_dir / "command.json").read_text())["returnCode"] == 1
    kept = [path for path in out_dir.iterdir() if path.is_file()]
    assert not [path.name for path in kept if digits.encode() in path.read_bytes()]
    verification = verify_run(out_dir)
    assert verification.inventory_status == "complete"
    assert verification.run_succeeded is False
    _publish_one(monkeypatch, staged, manifest, ok=False)


def _digit_event(head: str = "") -> tuple[str, str]:
    digits = "1" * 5000
    event = (
        '{"type": "item.started", ' + head + '"item": {"id": "call-1", "type": '
        '"mcp_tool_call", "server": "thesis_tool_evidence", "tool": "calculate", '
        '"arguments": {"inputs": {"a": ' + digits + '}}, "status": "in_progress"}}'
    )
    return digits, event


def test_undecodable_event_redaction_would_hide_is_still_a_command_failure(
    tmp_path, monkeypatch
):
    """The same undecodable event, with a credential-shaped value ahead of
    the integer. Redaction fell back to plain text for the line, its
    KEY=value rule ate the value's closing quote, and the event parser then
    hit that syntax error before the integer and skipped the line as
    diagnostic text: the run sealed its cells with the event gone. The
    stage must fail on the line before redaction can change it."""

    digits, event = _digit_event('"note": "API_KEY=abc", ')
    with pytest.raises(json.JSONDecodeError):
        json.loads(runner.redact_stream_line(event))
    staged = tmp_path / "staged"
    out_dir = staged / RUN_RELATIVE
    env = _codex_env(tmp_path, [f"print({event!r}, flush=True)"])
    completed = _run(out_dir, ["--codex-model", "test-model"], env)
    assert completed.returncode == 1, completed.stderr[-2000:]
    assert "Traceback" not in completed.stderr

    manifest = json.loads((out_dir / "manifest.json").read_text())
    assert manifest["ok"] is False
    assert manifest["cellsPath"] is None
    assert manifest["error"]["phase"] == "command"
    assert manifest["error"]["message"] == "agent command exited 1"
    trace = json.loads((out_dir / "codex_trace.json").read_text())
    assert trace["error"] == (
        "Codex stdout line 1 is JSON Python cannot decode (ValueError)"
    )
    kept = [path for path in out_dir.iterdir() if path.is_file()]
    assert not [path.name for path in kept if digits.encode() in path.read_bytes()]
    verification = verify_run(out_dir)
    assert verification.inventory_status == "complete"
    assert verification.run_succeeded is False
    _publish_one(monkeypatch, staged, manifest, ok=False)


def test_event_redaction_cannot_keep_as_json_fails_the_stage(monkeypatch):
    """A line that decodes but whose value-wise redaction gives out falls
    back to plain text. If that breaks its syntax, the event would be
    dropped as diagnostic text; the stage fails instead."""

    line = json.dumps({"type": "item.completed", "note": "API_KEY=abc"})
    assert json.loads(runner.redact_codex_stream(line, "stdout"))["note"] == (
        "API_KEY=[REDACTED]"
    )
    assert runner.redact_codex_stream("plain API_KEY=abc", "stderr") == (
        "plain API_KEY=[REDACTED]"
    )

    def gives_out(_value):
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(runner, "redact_json_value", gives_out)
    with pytest.raises(ValueError) as raised:
        runner.redact_codex_stream(f"diagnostic\n{line}", "stdout")
    assert str(raised.value) == (
        "Codex stdout line 2 is an event redaction cannot keep as JSON"
    )
    # Plain-text redaction cannot vouch for the event (it misses a secret
    # behind a JSON escape), so even a line it would not change fails.
    clean = json.dumps({"type": "item.completed", "note": "clean"})
    with pytest.raises(ValueError) as raised:
        runner.redact_codex_stream(clean, "stdout")
    assert str(raised.value) == (
        "Codex stdout line 1 is an event redaction cannot keep as JSON"
    )


@pytest.mark.parametrize(
    "becomes",
    ['{"type": "item.completed"}', "[" + "1" * 5000 + "]"],
    ids=["decodes", "past-the-digit-limit"],
)
def test_text_redaction_cannot_turn_into_an_event(monkeypatch, becomes):
    """A line that is not JSON is diagnostic text to the event parser. If
    its redaction decoded, or raised what the parser does not catch, the
    line would change kind; the stage fails instead."""

    monkeypatch.setattr(runner, "redact_text", lambda _text: becomes)
    with pytest.raises(ValueError) as raised:
        runner.redact_codex_stream("not json", "stderr")
    assert str(raised.value) == (
        "Codex stderr line 1 is text redaction would not keep as text"
    )


def test_text_redaction_that_repairs_an_event_fails_the_stage():
    """A real line: an invalid escape after a credential-shaped key is a
    syntax error, and plain-text redaction replaces the value, which makes
    the line a decodable event. The stage fails rather than gain an event."""

    line = '{"type": "item.completed", "API_KEY":"\\q"}'
    with pytest.raises(json.JSONDecodeError):
        json.loads(line)
    json.loads(runner.redact_text(line))
    with pytest.raises(ValueError) as raised:
        runner.redact_codex_stream(line, "stderr")
    assert str(raised.value) == (
        "Codex stderr line 1 is text redaction would not keep as text"
    )


def test_timeout_before_an_undecodable_event_is_recorded_as_a_timeout(
    tmp_path, monkeypatch
):
    """The stage prints an undecodable event and then goes idle until the
    runner stops it (SIGTERM). The failure records the timeout the runner
    measured and the stopped process's exit, and keeps its own exit of 1."""

    digits, event = _digit_event()
    staged = tmp_path / "staged"
    out_dir = staged / RUN_RELATIVE
    env = {
        **_codex_env(
            tmp_path,
            [f"print({event!r}, flush=True)", "import time", "time.sleep(60)"],
        ),
        "THESIS_CODEX_IDLE_TIMEOUT_SECONDS": "2",
    }
    completed = _run(out_dir, ["--codex-model", "test-model"], env, timeout=120)
    assert completed.returncode == 1, completed.stderr[-2000:]
    assert "Traceback" not in completed.stderr

    manifest = json.loads((out_dir / "manifest.json").read_text())
    assert manifest["error"]["phase"] == "command"
    assert manifest["error"]["message"] == "agent command exited 1 after timing out"
    assert manifest["error"]["command"] == {"returnCode": 1, "timedOut": True}
    command = json.loads((out_dir / "command.json").read_text())
    assert command["returnCode"] == 1
    assert command["timedOut"] is True
    assert command["timeoutReason"] == "idle"
    assert command["processReturnCode"] == -signal.SIGTERM
    assert command["terminatedAfterOutput"] is False
    trace = json.loads((out_dir / "codex_trace.json").read_text())
    assert trace["timedOut"] is True
    assert trace["timeoutReason"] == "idle"
    assert trace["processReturnCode"] == -signal.SIGTERM
    assert trace["terminatedAfterOutput"] is False
    assert trace["effectiveReturnCode"] == 1
    kept = [path for path in out_dir.iterdir() if path.is_file()]
    assert not [path.name for path in kept if digits.encode() in path.read_bytes()]
    verification = verify_run(out_dir)
    assert verification.inventory_status == "complete"
    assert verification.run_succeeded is False
    _publish_one(monkeypatch, staged, manifest, ok=False)


def test_undecodable_review_falls_back_to_its_summary():
    """The reviewer's output goes through the same extraction; one it cannot
    decode is a review with no fixes, not a crash."""

    for text in ("[" + "1" * 5000 + "]", "[" * 1_000_000 + "]" * 1_000_000):
        review = runner.parse_review_payload(text)
        assert review["requiredFixes"] == []
        assert review["summary"] == text[:240]


# Agent output bytes that are not UTF-8. Decoding a --command stage's output
# used to raise past every failure path, so the runner wrote no record. Each
# such byte is now replaced and the run is recorded on its merits.
# name: (statements the --command agent runs, the failure phase or None)
NON_UTF8: dict[str, tuple[str, str | None]] = {
    "latin-1-stderr-beside-a-valid-cell": (
        "sys.stderr.buffer.write(b'caf\\xe9\\n')\n"
        "sys.stdout.buffer.write(CELL + b'\\n')",
        None,
    ),
    "stray-byte-after-a-valid-cell": (
        "sys.stdout.buffer.write(CELL + b'\\n\\xff\\n')",
        None,
    ),
    "only-undecodable-bytes": ("sys.stdout.buffer.write(b'\\xff\\xfe\\n')", "parse"),
}


@pytest.mark.parametrize("name", sorted(NON_UTF8))
def test_non_utf8_agent_output_is_recorded(tmp_path, monkeypatch, name):
    statements, phase = NON_UTF8[name]
    staged = tmp_path / "staged"
    out_dir = staged / RUN_RELATIVE
    agent = tmp_path / "agent.py"
    agent.write_text(
        "import sys\n"
        "sys.stdin.read()\n"
        f"CELL = {json.dumps(VALID_CELL).encode()!r}\n"
        f"{statements}\n"
    )
    args = ["--command", f"{shlex.quote(sys.executable)} {shlex.quote(str(agent))}"]
    completed = _run(out_dir, args)

    manifest = json.loads((out_dir / "manifest.json").read_text())
    ok = phase is None
    assert completed.returncode == int(not ok), completed.stderr[-2000:]
    assert manifest["ok"] is ok
    assert (manifest.get("error") or {}).get("phase") == phase
    captured = (out_dir / "stdout.txt").read_text() + (
        out_dir / "stderr.txt"
    ).read_text()
    assert "�" in captured
    verification = verify_run(out_dir)
    assert verification.inventory_status == "complete"
    assert verification.run_succeeded is ok
    if manifest["cellsPath"] is not None:
        assert _publisher_replay_ok(out_dir, manifest) is ok
    else:
        _publish_one(monkeypatch, staged, manifest, ok=ok)


# The runner's own reads and writes in the run dir, failed from outside the
# guard's view (as file flags, ACLs or a full disk would fail them).
IO_FAILURES = [
    ("write_bytes", "command.json", "write command.json"),
    ("write_bytes", "manifest.json", "write manifest.json"),
    ("read_bytes", "parsed_cells.json", "read parsed_cells.json"),
]


@pytest.mark.parametrize(("method", "name", "expected"), IO_FAILURES)
def test_run_dir_io_failure_ends_with_no_record(tmp_path, method, name, expected):
    """The runner cannot record a run in a run dir it cannot read or write:
    it exits 1 with no manifest and says why, as for an unsafe run dir."""

    wrapper = tmp_path / "runner_with_io_failure.py"
    wrapper.write_text(
        "\n".join(
            [
                "import pathlib, runpy, sys",
                f"sys.path.insert(0, {str(RUNNER.parent)!r})",
                f"real = pathlib.Path.{method}",
                "def failing(self, *args, **kwargs):",
                f"    if self.name == {name!r}:",
                "        raise PermissionError(1, 'not permitted', str(self))",
                "    return real(self, *args, **kwargs)",
                f"pathlib.Path.{method} = failing",
                f"sys.argv[0] = {str(RUNNER)!r}",
                f"runpy.run_path({str(RUNNER)!r}, run_name='__main__')",
            ]
        )
        + "\n"
    )
    out_dir = tmp_path / "run"
    agent = _command(tmp_path, "agent", text=OUTPUTS["valid"])
    completed = subprocess.run(
        [
            sys.executable,
            str(wrapper),
            "--series",
            "test.codex_rate",
            "--period",
            "2030-01",
            "--command",
            agent,
            "--out-dir",
            str(out_dir),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=300,
    )

    assert completed.returncode == 1
    assert f"run directory I/O failed: {expected}: " in completed.stderr
    assert "Traceback" not in completed.stderr
    assert not (out_dir / "manifest.json").exists()


def test_rebuild_that_cannot_remove_the_stage_tree_names_what_is_left(
    tmp_path, monkeypatch
):
    """When the stage's tree cannot be removed, the run ends unsafe and the
    error names the directory left beside the run dir."""

    monkeypatch.setattr(runner, "git_porcelain_lines", lambda _out_dir: [])
    out_dir = tmp_path / "run"
    out_dir.mkdir()
    (out_dir / "prompt.md").write_text("p")
    pre = runner.workspace_guard_snapshot(out_dir)
    try:
        (out_dir / "planted.txt").write_text("x")
        assert runner.workspace_guard_violations(pre, out_dir, {ALLOWED})

        def cannot_remove(_parent_fd, name):
            raise PermissionError(1, "Operation not permitted", name)

        monkeypatch.setattr(runner, "_remove_tree_at", cannot_remove)
        with pytest.raises(runner.UnsafeRunDirError) as raised:
            runner.restore_run_dir(pre, out_dir, {ALLOWED})
    finally:
        runner.close_workspace_guard(pre)
    left = [name for name in os.listdir(tmp_path) if name.startswith(".run.stage-")]
    assert len(left) == 1
    assert str(raised.value).startswith(
        "run directory rebuilt, but the stage's tree could not be removed: "
    )
    assert str(raised.value).endswith(
        f"; the stage's tree is left at {tmp_path / left[0]}"
    )
    assert (tmp_path / left[0] / "planted.txt").read_text() == "x"
    assert sorted(os.listdir(out_dir)) == ["prompt.md"]
    assert (out_dir / "prompt.md").read_text() == "p"


@pytest.mark.skipif(os.geteuid() == 0, reason="root renames in any directory")
@pytest.mark.parametrize(
    ("parent_mode", "failed", "suffix"),
    [
        (
            0o500,
            "Permission denied: 'run' -> '.run.stage-",
            "; the stage's tree is left in place at {out_dir}",
        ),
        (
            0o600,
            "Permission denied: 'run'",
            "; the run directory could not be looked up, so anything the stage "
            "left there is still at {out_dir}",
        ),
    ],
    ids=["cannot-move-aside", "cannot-look-up"],
)
def test_rebuild_that_cannot_move_the_stage_tree_says_it_is_in_place(
    tmp_path, monkeypatch, parent_mode, failed, suffix
):
    """The stage takes write (or search) permission from the run dir's
    parent, so its tree cannot be moved aside. Nothing is rebuilt, nothing
    is made beside the run dir, and the error says what is still at the run
    dir's path, or that the runner could not look, rather than claiming a
    partial rebuild."""

    monkeypatch.setattr(runner, "git_porcelain_lines", lambda _out_dir: [])
    out_dir = tmp_path / "run"
    out_dir.mkdir()
    (out_dir / "prompt.md").write_text("p")
    pre = runner.workspace_guard_snapshot(out_dir)
    try:
        (out_dir / "planted.txt").write_text("x")
        assert runner.workspace_guard_violations(pre, out_dir, {ALLOWED})
        tmp_path.chmod(parent_mode)
        try:
            with pytest.raises(runner.UnsafeRunDirError) as raised:
                runner.restore_run_dir(pre, out_dir, {ALLOWED})
        finally:
            tmp_path.chmod(0o700)
    finally:
        runner.close_workspace_guard(pre)

    message = str(raised.value)
    assert message.startswith(
        f"run directory could not be rebuilt: [Errno 13] {failed}"
    )
    assert message.endswith(suffix.format(out_dir=out_dir))
    assert "partial rebuild" not in message
    assert sorted(os.listdir(tmp_path)) == ["run"]
    assert (out_dir / "planted.txt").read_text() == "x"


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens any directory")
def test_rebuild_after_the_stage_removed_its_run_dir_claims_no_tree(
    tmp_path, monkeypatch
):
    """The stage removes its run dir and then takes search permission from
    the parent. The runner cannot tell what is at the path, so the error
    says that, and does not claim the stage's tree is there."""

    monkeypatch.setattr(runner, "git_porcelain_lines", lambda _out_dir: [])
    out_dir = tmp_path / "run"
    out_dir.mkdir()
    (out_dir / "prompt.md").write_text("p")
    pre = runner.workspace_guard_snapshot(out_dir)
    try:
        shutil.rmtree(out_dir)
        assert runner.workspace_guard_violations(pre, out_dir, {ALLOWED})
        tmp_path.chmod(0o600)
        try:
            with pytest.raises(runner.UnsafeRunDirError) as raised:
                runner.restore_run_dir(pre, out_dir, {ALLOWED})
        finally:
            tmp_path.chmod(0o700)
    finally:
        runner.close_workspace_guard(pre)

    message = str(raised.value)
    assert "the stage's tree is left" not in message
    assert message.endswith(
        "; the run directory could not be looked up, so anything the stage "
        f"left there is still at {out_dir}"
    )
    assert os.listdir(tmp_path) == []


def test_rebuild_that_fails_with_another_error_names_what_is_left(
    tmp_path, monkeypatch
):
    """An error that is not an OSError while rebuilding (memory, say) still
    ends the run unsafe, removes the partial rebuild, and names the stage's
    tree beside the run dir, rather than escaping as a traceback."""

    monkeypatch.setattr(runner, "git_porcelain_lines", lambda _out_dir: [])
    out_dir = tmp_path / "run"
    out_dir.mkdir()
    (out_dir / "prompt.md").write_text("p")
    pre = runner.workspace_guard_snapshot(out_dir)
    try:
        (out_dir / "planted.txt").write_text("x")
        assert runner.workspace_guard_violations(pre, out_dir, {ALLOWED})

        def out_of_memory(*_args):
            raise MemoryError("no room")

        monkeypatch.setattr(runner, "_write_run_dir", out_of_memory)
        with pytest.raises(runner.UnsafeRunDirError) as raised:
            runner.restore_run_dir(pre, out_dir, {ALLOWED})
    finally:
        runner.close_workspace_guard(pre)

    (aside,) = os.listdir(tmp_path)
    assert aside.startswith(".run.stage-")
    assert str(raised.value) == (
        "run directory could not be rebuilt: MemoryError: no room; "
        f"the stage's tree is left at {tmp_path / aside}"
    )


def test_the_poll_reads_a_last_message_only_up_to_the_read_limit(tmp_path, monkeypatch):
    """The stage can grow its last-message file without bound (a sparse
    truncate, say). The poll stops at the read limit and reads such a file
    as no output yet, so the timeouts and the guard still run."""

    monkeypatch.setattr(runner, "RUN_DIR_READ_LIMIT", 8)
    path = tmp_path / "codex_last_message.txt"
    path.write_bytes(b"x" * 8)
    polled = runner._poll_plain_file(path)
    assert polled is not None and polled[0] == "x" * 8
    # One byte over: a poll that read to EOF would return it, fast.
    with path.open("r+b") as handle:
        handle.truncate(runner.RUN_DIR_READ_LIMIT + 1)
    assert runner._poll_plain_file(path) is None

    # A file that grows after the poll's fstat is cut off at the limit too.
    # The growth is finite, so an uncapped poll fails the test, not the run.
    path.write_bytes(b"x" * 4)
    ident = (path.stat().st_dev, path.stat().st_ino)
    real_read = os.read
    made_up = []

    def growing(fd, size):
        data = real_read(fd, size)
        info = os.fstat(fd)
        if data or (info.st_dev, info.st_ino) != ident:
            return data
        made_up.append(size)
        assert len(made_up) <= 4, "the poll read past its limit"
        return b"y" * size

    with monkeypatch.context() as patch:
        patch.setattr(runner.os, "read", growing)
        polled = runner._poll_plain_file(path)
    assert polled is None

    # A link at the name is not followed.
    link = tmp_path / "link.txt"
    link.symlink_to(path)
    assert runner._poll_plain_file(link) is None


@pytest.mark.parametrize("removal", ["removed", "denied", "vanishing"])
def test_rebuild_that_fails_partway_leaves_nothing_at_the_run_dir_path(
    tmp_path, monkeypatch, removal
):
    """A write fails partway through the rebuild (a full disk, say). The
    rebuild goes under a temporary name and is renamed into place only when
    whole, so the run dir's path holds nothing, the partial rebuild is
    removed, and the error names what is left beside the run dir."""

    monkeypatch.setattr(runner, "git_porcelain_lines", lambda _out_dir: [])
    out_dir = tmp_path / "run"
    out_dir.mkdir()
    for name in ("prompt.md", "stdout.txt", "command.json"):
        (out_dir / name).write_text(name)
    pre = runner.workspace_guard_snapshot(out_dir)
    try:
        (out_dir / "planted.txt").write_text("x")
        assert runner.workspace_guard_violations(pre, out_dir, {ALLOWED})

        real_create = runner._create_file_at
        created = []

        def disk_full(dir_fd, name, content, mode):
            created.append(name)
            if len(created) == 2:
                raise OSError(errno.ENOSPC, "No space left on device", name)
            real_create(dir_fd, name, content, mode)

        monkeypatch.setattr(runner, "_create_file_at", disk_full)
        if removal != "removed":
            real_remove = runner._remove_tree_at
            # "vanishing": an entry goes missing mid-walk (a concurrent
            # remover), which must not read as the rebuild being gone.
            error = PermissionError if removal == "denied" else FileNotFoundError

            def keep_rebuild(parent_fd, name):
                if name.startswith(".run.build-"):
                    raise error(1, "cannot remove", name)
                real_remove(parent_fd, name)

            monkeypatch.setattr(runner, "_remove_tree_at", keep_rebuild)
        with pytest.raises(runner.UnsafeRunDirError) as raised:
            runner.restore_run_dir(pre, out_dir, {ALLOWED})
    finally:
        runner.close_workspace_guard(pre)

    assert not os.path.lexists(out_dir)
    names = os.listdir(tmp_path)
    (aside,) = [name for name in names if name.startswith(".run.stage-")]
    assert (tmp_path / aside / "planted.txt").read_text() == "x"
    rebuilds = [name for name in names if name.startswith(".run.build-")]
    left = f"; the stage's tree is left at {tmp_path / aside}"
    if removal == "removed":
        assert rebuilds == []
    else:
        (rebuild,) = rebuilds
        left = f"; a partial rebuild is left at {tmp_path / rebuild}{left}"
        assert len(os.listdir(tmp_path / rebuild)) == 1
    assert str(raised.value) == (
        "run directory could not be rebuilt: [Errno 28] No space left on device: "
        f"'{created[1]}'{left}"
    )


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs FIFOs")
def test_stage_that_leaves_a_fifo_for_its_last_message_is_recorded(
    tmp_path, monkeypatch
):
    """Codex's last-message file is a path the stage can write. A FIFO
    there blocked the runner's poll in open() until a writer came, past both
    timeouts and the guard. The poll now reads it as no output yet, the
    guard sees a stage output that is not a plain file, and the run is a
    workspace_hygiene failed trace."""

    staged = tmp_path / "staged"
    out_dir = staged / RUN_RELATIVE
    env = _codex_env(
        tmp_path,
        ["import os, time", "os.mkfifo(last_message)", "time.sleep(3)", "sys.exit(0)"],
    )
    args = ["--codex-model", "test-model", "--codex-sandbox", "workspace-write"]
    completed = _run(out_dir, args, env, timeout=120)
    assert completed.returncode == 1, completed.stderr[-2000:]
    assert "Traceback" not in completed.stderr

    manifest = json.loads((out_dir / "manifest.json").read_text())
    assert manifest["ok"] is False
    assert manifest["error"]["phase"] == "workspace_hygiene"
    assert manifest["error"]["message"].endswith(
        "stage output is not a plain readable file after agent stage: "
        "codex_last_message.txt"
    )
    last_message = out_dir / "codex_last_message.txt"
    assert stat.S_ISREG(os.lstat(last_message).st_mode)
    assert last_message.read_bytes() == b""
    (listed,) = [
        ref
        for ref in manifest["artifacts"]
        if ref["path"].endswith("/codex_last_message.txt")
    ]
    assert listed["bytes"] == 0
    verification = verify_run(out_dir)
    assert verification.inventory_status == "complete"
    assert verification.run_succeeded is False
    _publish_one(monkeypatch, staged, manifest, ok=False)


MACOS_LOCKS = {
    # Neither file flags nor ACLs are in the guard's fingerprint: the stage
    # passes the guard and the runner's next write into the run dir fails.
    "last-message-immutable": "os.chflags(last_message, stat.UF_IMMUTABLE)",
    "run-dir-immutable": "os.chflags(last_message.parent, stat.UF_IMMUTABLE)",
    "run-dir-acl-denies-new-files": (
        "subprocess.run(['/bin/chmod', '+a', 'everyone deny add_file', "
        "str(last_message.parent)], check=True)"
    ),
}


@pytest.mark.skipif(
    sys.platform != "darwin", reason="macOS file flags and ACLs (chflags, chmod +a)"
)
@pytest.mark.parametrize("name", sorted(MACOS_LOCKS))
def test_stage_that_locks_the_run_dir_on_macos_ends_with_no_record(tmp_path, name):
    out_dir = tmp_path / "day" / "run"
    env = _codex_env(
        tmp_path,
        [
            "import atexit, os, stat, subprocess",
            f"atexit.register(lambda: {MACOS_LOCKS[name]})",
        ],
    )
    args = ["--codex-model", "test-model", "--codex-sandbox", "workspace-write"]
    try:
        completed = _run(out_dir, args, env)
    finally:
        _clear_macos_locks(out_dir.parent)

    assert completed.returncode == 1
    assert "run directory I/O failed: write " in completed.stderr
    assert "Traceback" not in completed.stderr
    assert not (out_dir / "manifest.json").exists()


def _clear_macos_locks(root: Path) -> None:
    """Clear the file flags and ACLs a stage set anywhere under ``root``,
    including a stage tree the runner moved aside, so pytest can remove it."""

    if not root.exists():
        return
    for dirpath, dirnames, filenames in os.walk(root):
        for name in [".", *dirnames, *filenames]:
            os.chflags(os.path.join(dirpath, name), 0, follow_symlinks=False)
    subprocess.run(["/bin/chmod", "-RN", str(root)], check=True)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS ACLs (chmod +a)")
def test_stage_that_makes_the_tool_evidence_spool_undeletable_is_recorded(
    tmp_path,
):
    """The tool-evidence spool lives in TMPDIR, which the stage can write.
    A stage that denies the spool's deletion leaves it behind; the run is
    recorded as usual."""

    out_dir = tmp_path / "staged" / RUN_RELATIVE
    record = tmp_path / "spool.txt"
    env = _codex_env(
        tmp_path,
        [
            "import subprocess",
            "spool = next(",
            "    pathlib.Path(json.loads(arg.split('=', 1)[1])[2]).parent",
            "    for arg in args",
            "    if '.args=' in arg and 'thesis-tool-evidence-' in arg",
            ")",
            f"pathlib.Path({str(record)!r}).write_text(str(spool))",
            "subprocess.run(",
            "    ['/bin/chmod', '+a', 'everyone deny delete', str(spool)], check=True",
            ")",
        ],
    )
    left_behind = False
    try:
        completed = _run(out_dir, ["--codex-model", "test-model"], env)
    finally:
        if record.exists() and Path(record.read_text()).exists():
            left_behind = True
            spool = Path(record.read_text())
            subprocess.run(["/bin/chmod", "-RN", str(spool)], check=True)
            shutil.rmtree(spool)

    assert record.exists(), completed.stderr[-2000:]
    assert left_behind  # the stage's ACL took effect: cleanup could not remove it
    assert completed.returncode == 0, completed.stderr[-2000:]
    manifest = json.loads((out_dir / "manifest.json").read_text())
    assert manifest["ok"] is True
    assert verify_run(out_dir).inventory_status == "complete"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS ACLs (chmod +a)")
def test_stage_that_denies_stat_on_new_run_files_is_recorded(tmp_path):
    """The stage leaves an inherited ACL on the run dir that denies reading
    the attributes of every file created there afterwards. The runner can
    still read what it writes, and sizes its refs from those bytes."""

    staged = tmp_path / "staged"
    out_dir = staged / RUN_RELATIVE
    agent = tmp_path / "agent.py"
    agent.write_text(
        "\n".join(
            [
                "import os, subprocess, sys",
                "sys.stdin.read()",
                "subprocess.run(['/bin/chmod', '+a',"
                " 'everyone deny readattr,file_inherit,only_inherit',"
                " os.path.dirname(sys.argv[1])], check=True)",
                f"print({json.dumps(VALID_CELL)!r})",
            ]
        )
        + "\n"
    )
    command = f"{shlex.quote(sys.executable)} {shlex.quote(str(agent))} {{prompt_path}}"
    try:
        completed = _run(out_dir, ["--command", command])
        # Path.exists() stats, so a file the ACL covers looks missing.
        hidden = not (out_dir / "normalized_cells.json").exists()
    finally:
        _clear_macos_locks(staged)

    assert completed.returncode == 0, completed.stderr[-2000:]
    assert hidden and (out_dir / "normalized_cells.json").is_file()
    manifest = json.loads((out_dir / "manifest.json").read_text())
    assert manifest["ok"] is True
    verification = verify_run(out_dir)
    assert verification.inventory_status == "complete"
    assert verification.run_succeeded is True
    assert _publisher_replay_ok(out_dir, manifest) is True


# --- Invariants over every stage-outcome combination ------------------------

FLOWS = {
    # name: (forecaster kwargs, reviewer exit or None, failed?)
    "single-ok": ({}, None, False),
    "single-fails": ({"exit_code": 2}, None, True),
    "draft-fails": ({"exit_code": 2}, 0, True),
    "reviewer-fails": ({}, 1, True),
    "revision-fails": ({"revision_exit": 4}, 0, True),
    "reviewed-ok": ({}, 0, False),
}


@pytest.mark.parametrize("output", sorted(OUTPUTS))
@pytest.mark.parametrize("flow", sorted(FLOWS))
def test_a_failed_run_is_never_a_validator_status_mismatch(
    tmp_path, monkeypatch, flow, output
):
    """Exhaustive over the finite space of stage outcomes and output kinds.

    I1  the runner exits 0 exactly when the manifest is ok;
    I2  a run that seals cells has exactly its validation status, and the
        publisher's validator replay agrees with it;
    I3  a run with a failed stage seals no cells and records phase command;
    I4  only a run whose stages all succeeded with valid output is ok;
    I5  custody verifies every outcome with a complete inventory;
    I6  the publisher retains every outcome that seals no cells.
    """

    forecaster, reviewer, stage_failed = FLOWS[flow]
    staged = tmp_path / "staged"
    out_dir = staged / RUN_RELATIVE
    args = [
        "--command",
        _command(tmp_path, "agent", text=OUTPUTS[output], **forecaster),
    ]
    if reviewer is not None:
        args += [
            "--pre-submit-review-command",
            _command(tmp_path, "reviewer", text=REVIEW, exit_code=reviewer),
        ]
    completed = _run(out_dir, args)
    manifest = json.loads((out_dir / "manifest.json").read_text())

    assert (completed.returncode == 0) is manifest["ok"]  # I1
    if manifest["cellsPath"] is not None:  # I2
        assert manifest["ok"] is manifest["validation"]["ok"]
        assert _publisher_replay_ok(out_dir, manifest) is manifest["ok"]
    if stage_failed:  # I3
        assert manifest["cellsPath"] is None
        assert manifest["error"]["phase"] == "command"
    assert manifest["ok"] is (not stage_failed and output == "valid")  # I4
    verification = verify_run(out_dir)  # I5
    assert verification.inventory_status == "complete"
    assert verification.run_succeeded is manifest["ok"]
    if manifest["cellsPath"] is None:  # I6
        _publish_one(monkeypatch, staged, manifest, ok=manifest["ok"])


@settings(max_examples=300, deadline=None)
@given(
    return_code=st.integers(min_value=-15, max_value=255),
    timed_out=st.booleans(),
    evidence_failure=st.one_of(st.none(), st.text(min_size=1)),
    mutations=st.lists(st.text(min_size=1), max_size=3),
    review_status=st.sampled_from(
        [None, "draft_failed", "review_failed", "revision_failed", "completed"]
    ),
    last_error=st.one_of(st.none(), st.text()),
)
def test_stage_failure_records_every_non_validation_failure(
    return_code, timed_out, evidence_failure, mutations, review_status, last_error
):
    """A run may parse its output exactly when no stage failed, and the phase
    follows a fixed precedence: tool evidence, workspace, command."""

    result: dict[str, Any] = {
        "returnCode": return_code,
        "timedOut": timed_out,
        "codexTrace": {"lastError": last_error},
    }
    if evidence_failure is not None:
        result["toolEvidenceFailure"] = evidence_failure
    failure = runner.stage_failure(result, mutations, review_status)
    clean = evidence_failure is None and not mutations and return_code == 0
    assert (failure is None) is clean
    if evidence_failure is not None:
        assert failure == ("tool_evidence", evidence_failure)
    elif mutations:
        assert failure[0] == "workspace_hygiene"
        assert failure[1].endswith(f"({len(mutations)} violation(s)): {mutations[0]}")
    elif failure is not None:
        label = runner.FAILED_STAGE_LABELS.get(review_status or "", "agent command")
        expected = f"{label} exited {return_code}"
        expected += " after timing out" if timed_out else ""
        expected += f": {last_error}" if last_error else ""
        assert failure == ("command", expected)
    assert runner.stage_failure(None, [], review_status) is None


# --- The guard sees and undoes every run-dir mutation -----------------------

ARTIFACTS = ("prompt.md", "stdout.txt", "command.json", "draft_stdout.txt")
ALLOWED = "codex_last_message.txt"
NAMES = (*ARTIFACTS, ALLOWED, "planted.txt", "nested", ".")
OPS = [
    "write",
    "mkdir",
    "link_out",
    "link_in",
    "hardlink",
    "delete",
    "chmod",
    "nested",
    "lock",
    "relink",
]
MUTATION = st.tuples(
    st.sampled_from(OPS),
    st.sampled_from(NAMES),
    st.binary(max_size=8),
    st.sampled_from([0o000, 0o200, 0o500, 0o600, 0o644, 0o755]),
)


def _remove(path: Path) -> None:
    """Remove path the way an agent would, links themselves and not their
    targets. The guard's own remover is what is under test."""

    if path.is_symlink() or not path.is_dir():
        path.unlink()
        return
    path.chmod(0o700)
    for child in path.iterdir():
        _remove(child)
    path.rmdir()


def _mutate(out_dir: Path, outside: Path, op: str, name: str, data: bytes, mode: int):
    """One agent write. A write the agent's own permissions refuse is a
    no-op, as it would be in the sandbox."""

    path = out_dir / name
    try:
        if name == ".":
            real_run_dir = out_dir.is_dir() and not out_dir.is_symlink()
            moved = out_dir.with_name("moved")
            if op == "delete" and (out_dir.is_symlink() or out_dir.exists()):
                _remove(out_dir)
            elif op == "relink" and real_run_dir and not moved.exists():
                # The run dir becomes a link to the directory it was.
                out_dir.rename(moved)
                out_dir.symlink_to(moved)
            elif op == "lock" and real_run_dir:
                out_dir.chmod(mode & 0o700)
            return
        real_dir = path.is_dir() and not path.is_symlink()
        if op in {"mkdir", "link_out", "link_in", "hardlink"} and (
            path.is_symlink() or path.exists()
        ):
            _remove(path)
        prompt_md = out_dir / "prompt.md"
        if op == "write" and not real_dir:
            path.unlink(missing_ok=True)
            path.write_bytes(data)
        elif op == "mkdir":
            path.mkdir()
        elif op == "link_out":
            path.symlink_to(outside)
        elif op == "link_in":
            path.symlink_to(prompt_md)
        elif op == "hardlink" and prompt_md.is_file() and not prompt_md.is_symlink():
            os.link(prompt_md, path)
        elif op == "delete" and (path.is_symlink() or path.exists()):
            _remove(path)
        elif op == "chmod" and path.is_file() and not path.is_symlink():
            path.chmod(mode)
        elif op == "nested" and real_dir:
            (path / "inner.txt").write_bytes(data)
        elif op == "lock" and real_dir:
            path.chmod(mode & 0o700)
    except OSError:
        pass


def _observe(path: Path) -> Any:
    """What is at path, by the test's own lstat walk that never follows a
    link: a link's target; a file's mode, size, link count and bytes (None
    when unreadable); a directory's mode and everything below it."""

    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    mode = stat.S_IMODE(info.st_mode)
    if stat.S_ISLNK(info.st_mode):
        return ("link", os.readlink(path))
    if stat.S_ISREG(info.st_mode):
        try:
            content = path.read_bytes()
        except PermissionError:
            content = None
        return ("file", mode, info.st_size, info.st_nlink, content)
    if not stat.S_ISDIR(info.st_mode):
        return ("other", stat.S_IFMT(info.st_mode))
    path.chmod(0o700)  # list everything, then put the mode back
    try:
        children = {child.name: _observe(child) for child in path.iterdir()}
    finally:
        path.chmod(mode)
    return ("dir", mode, children)


def _judged(observed: Any) -> Any:
    """The run dir as the guard must judge it: a stage output that is a plain
    file the runner can read and rewrite as its own is allowed."""

    if observed is None or observed[0] != "dir":
        return observed
    children = dict(observed[2])
    output = children.get(ALLOWED)
    if (
        output is not None
        and output[0] == "file"
        and output[4] is not None
        and output[3] == 1
        and output[1] & 0o600 == 0o600
    ):
        del children[ALLOWED]
    return ("dir", observed[1], children)


@settings(
    max_examples=300,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    contents=st.dictionaries(
        st.sampled_from(ARTIFACTS), st.binary(max_size=16), min_size=1
    ),
    mutations=st.lists(MUTATION, max_size=6),
)
@example(
    # A stage output the runner could read but not rewrite.
    contents={"prompt.md": b"p"},
    mutations=[("write", ALLOWED, b"x", 0o600), ("chmod", ALLOWED, b"", 0o500)],
)
@example(
    # The run dir replaced by a link to the directory it was, then written
    # through.
    contents={"prompt.md": b"p"},
    mutations=[("relink", ".", b"", 0o600), ("write", "planted.txt", b"x", 0o600)],
)
@example(
    # A second name for a runner artifact.
    contents={"prompt.md": b"p"},
    mutations=[("hardlink", ALLOWED, b"", 0o600)],
)
@example(
    # A write inside a new subdirectory, then that subdirectory locked.
    contents={"prompt.md": b"p"},
    mutations=[
        ("mkdir", "nested", b"", 0o600),
        ("nested", "nested", b"x", 0o600),
        ("lock", "nested", b"", 0o000),
    ],
)
@example(
    # A plain stage output beside a plant: rebuilt, and the output kept.
    contents={"prompt.md": b"p"},
    mutations=[
        ("write", ALLOWED, b"cells", 0o600),
        ("write", "planted.txt", b"x", 0o600),
    ],
)
def test_guard_sees_and_undoes_every_run_dir_mutation(
    tmp_path_factory, monkeypatch, contents, mutations
):
    """For any run dir and any sequence of agent writes, links, hard links,
    permission changes and replacements of the run dir itself: the guard
    reports a violation exactly when the run dir differs from the runner's
    pre-stage state plus a plain stage output file, and rebuilding returns
    it to exactly that state: the stage output kept, as a plain file the
    runner owns, exactly when it was plain. The rebuild never writes, chmods
    or removes through a link, and leaves nothing of its own beside the run
    dir."""

    monkeypatch.setattr(runner, "git_porcelain_lines", lambda _out_dir: [])
    root = tmp_path_factory.mktemp("guard")
    out_dir = root / "run"
    out_dir.mkdir()
    outside = root / "outside.txt"
    outside.write_bytes(b"untouched")
    for name, data in contents.items():
        (out_dir / name).write_bytes(data)
    pristine = _observe(out_dir)
    pre = runner.workspace_guard_snapshot(out_dir)
    try:
        for mutation in mutations:
            _mutate(out_dir, outside, *mutation)
        moved = _observe(root / "moved")
        after = _observe(out_dir)
        changed = _judged(after) != pristine
        output = after[2].get(ALLOWED) if after and after[0] == "dir" else None
        plain_output = (
            _judged(("dir", 0, {ALLOWED: output}))[2] == {} if output else False
        )
        violations = runner.workspace_guard_violations(pre, out_dir, {ALLOWED})
        assert bool(violations) is changed, violations
        if violations:
            runner.restore_run_dir(pre, out_dir, {ALLOWED})
    finally:
        runner.close_workspace_guard(pre)
    assert _judged(_observe(out_dir)) == pristine
    if violations:
        assert _observe(out_dir / ALLOWED) == (
            ("file", 0o644, output[2], 1, output[4]) if plain_output else None
        )
    assert _observe(root / "moved") == moved
    assert outside.read_bytes() == b"untouched"
    expected = {"run", "outside.txt", *(["moved"] if moved is not None else [])}
    assert set(os.listdir(root)) == expected
    _remove(root)


# --- Custody refuses forged stage-failure records ---------------------------


PLANT = "(last_message.parent / 'planted.txt').write_text('x')"
EXIT_3 = [
    "import atexit, os",
    "atexit.register(lambda: (sys.stdout.flush(), os._exit(3)))",
]
# kind: (codex lines, or None for a --command run; the phase it records, or
# None for a run that parsed: "valid" seals ok, "invalid" fails validation)
FAILED_RUNS: dict[str, tuple[list[str] | None, str | None]] = {
    "valid": (None, None),
    "invalid": (None, None),
    "command": (None, "command"),
    "review_failed": (None, "command"),
    "reviewed_parse": (None, "parse"),
    "workspace_hygiene": ([PLANT], "workspace_hygiene"),
    "hygiene_exit": ([PLANT, *EXIT_3], "workspace_hygiene"),
    "guarded_exit": (EXIT_3, "command"),
}


def _failed_run(root: Path, kind: str) -> Path:
    """A freshly sealed run of one of the FAILED_RUNS kinds. Sealed paths
    outside the checkout are absolute, so each forgery seals its own."""

    out_dir = root / "run"
    codex_lines, phase = FAILED_RUNS[kind]
    env = None
    if codex_lines is not None:
        env = _codex_env(root, codex_lines)
        args = ["--codex-model", "test-model", "--codex-sandbox", "workspace-write"]
    elif kind in {"valid", "invalid", "command"}:
        output = "invalid" if kind == "invalid" else "valid"
        exit_code = 2 if kind == "command" else 0
        agent = _command(root, "agent", text=OUTPUTS[output], exit_code=exit_code)
        args = ["--command", agent]
    else:
        agent = _command(
            root,
            "agent",
            text=OUTPUTS["valid"],
            revision_text=OUTPUTS["unparseable"],
        )
        reviewer = _command(
            root, "reviewer", text=REVIEW, exit_code=int(kind == "review_failed")
        )
        args = ["--command", agent, "--pre-submit-review-command", reviewer]
    completed = _run(out_dir, args, env)
    assert completed.returncode == int(kind != "valid"), completed.stderr[-2000:]
    manifest = json.loads((out_dir / "manifest.json").read_text())
    assert (manifest.get("error") or {}).get("phase") == phase
    return out_dir


def _reseal(out_dir: Path, edit) -> None:
    """Apply ``edit(out_dir, manifest, artifacts, refs)`` and re-seal
    hash-consistently, so
    the semantic guard, not an integrity mismatch, is what refuses it.
    ``artifacts`` maps a filename to its parsed JSON for rewriting."""

    manifest = json.loads((out_dir / "manifest.json").read_text())
    manifest.pop("custodyRootSha256", None)
    refs = [
        ref
        for ref in manifest["artifacts"]
        if Path(str(ref["path"])).name != "manifest.json"
    ]
    artifacts: dict[str, Any] = {}
    edit(out_dir, manifest, artifacts, refs)
    for filename, payload in artifacts.items():
        ref = runner.write_artifact(
            out_dir,
            next(
                str(r["artifactType"])
                for r in refs
                if Path(str(r["path"])).name == filename
            ),
            filename,
            json.dumps(payload, indent=2),
            manifest["runStartedAt"],
        )
        refs = [r if Path(str(r["path"])).name != filename else ref for r in refs]
    manifest["artifacts"] = refs
    runner.finalize_manifest(out_dir, manifest["runStartedAt"], manifest, refs)


def _set_phase(phase: str):
    def edit(_out_dir, manifest, artifacts, _refs):
        manifest["error"]["phase"] = phase
        artifacts["error.json"] = manifest["error"]

    edit.__name__ = f"relabelled_{phase}"
    return edit


def _presents_complete(_out_dir, manifest, _artifacts, _refs):
    manifest["ok"] = True
    manifest["validation"] = {"ok": True}


def _post_parse_artifact(out_dir, manifest, _artifacts, refs):
    refs.append(
        runner.write_artifact(
            out_dir,
            "parsed_cell",
            "parsed_cells.json",
            "[]\n",
            manifest["runStartedAt"],
        )
    )


def _stage_succeeded(out_dir, _manifest, artifacts, _refs):
    command = json.loads((out_dir / "command.json").read_text())
    command["returnCode"] = 0
    artifacts["command.json"] = command


def _mutations_rewritten(_out_dir, manifest, _artifacts, _refs):
    manifest["workspaceHygiene"]["mutations"] = ["a mutation no stage recorded"]


def _hygiene_fabricated(_out_dir, manifest, _artifacts, _refs):
    manifest["workspaceHygiene"] = {
        "guarded": True,
        "mutations": ["a mutation no stage recorded"],
    }


def _error_timed_out(_out_dir, manifest, artifacts, _refs):
    manifest["error"]["command"]["timedOut"] = True
    artifacts["error.json"] = manifest["error"]


def _error_command_dropped(_out_dir, manifest, artifacts, _refs):
    manifest["error"]["command"] = None
    artifacts["error.json"] = manifest["error"]


def _earlier_stage_failed(out_dir, _manifest, artifacts, _refs):
    command = json.loads((out_dir / "draft_command.json").read_text())
    command["returnCode"] = 2
    artifacts["draft_command.json"] = command


def _timed_out_not_boolean(out_dir, manifest, artifacts, _refs):
    command = json.loads((out_dir / "command.json").read_text())
    command["timedOut"] = "yes"
    artifacts["command.json"] = command
    manifest["error"]["command"]["timedOut"] = "yes"
    artifacts["error.json"] = manifest["error"]


def _trace_shows_exit_0(out_dir, _manifest, artifacts, _refs):
    trace = json.loads((out_dir / "codex_trace.json").read_text())
    trace["effectiveReturnCode"] = 0
    artifacts["codex_trace.json"] = trace


_NO_RETURN_CODE = object()


def _pre_parse_exit(value: Any, name: str):
    """A pre-parse failure whose last stage's exit is rewritten to ``value``
    (or dropped), with error.command null to match: custody once accepted
    that pair for any exit that was not an int."""

    def edit(out_dir, manifest, artifacts, _refs):
        command = json.loads((out_dir / "command.json").read_text())
        if value is _NO_RETURN_CODE:
            command.pop("returnCode", None)
        else:
            command["returnCode"] = value
        artifacts["command.json"] = command
        manifest["error"]["command"] = None
        artifacts["error.json"] = manifest["error"]

    edit.__name__ = f"pre_parse_{name}"
    return edit


def _last_stage_exit(value: Any, name: str, backend: str | None = None):
    """Record ``value`` as a parsed run's last-stage exit, optionally
    relabelling that stage's backend as well."""

    def edit(out_dir, manifest, artifacts, refs):
        command = json.loads((out_dir / "command.json").read_text())
        if value is _NO_RETURN_CODE:
            del command["returnCode"]
        else:
            command["returnCode"] = value
        if backend is not None:
            command["backend"] = backend
        index = next(
            i
            for i, ref in enumerate(refs)
            if Path(str(ref["path"])).name == "command.json"
        )
        refs[index] = runner.write_artifact(
            out_dir,
            str(refs[index]["artifactType"]),
            "command.json",
            json.dumps(command, indent=2),
            manifest["runStartedAt"],
        )
        # The cells expose every earlier artifact ref as their activity log,
        # so the forger rewrites that log too; otherwise the activity check,
        # not the exit rule, is what refuses the edit.
        activity = [
            ref
            for ref in refs
            if ref.get("artifactType") not in {"cells_with_activity", "manifest"}
        ]
        cells = json.loads((out_dir / "cells.with_activity.json").read_text())
        artifacts["cells.with_activity.json"] = [
            {**cell, "activityLog": activity} for cell in cells
        ]

    edit.__name__ = f"last_stage_{name}"
    return edit


FINAL_STAGE = ("command.json", "stdout.txt", "stderr.txt", "revision_prompt.md")


def _final_stage_dropped(out_dir, _manifest, _artifacts, refs):
    for name in FINAL_STAGE:
        (out_dir / name).unlink()
    refs[:] = [ref for ref in refs if Path(str(ref["path"])).name not in FINAL_STAGE]


PARSED_RUN_EXIT = "a parsed run's last invocation stage exited nonzero"
FORGERIES = [
    ("command", _presents_complete, "does not present as failed"),
    (
        "command",
        _post_parse_artifact,
        "command-failure inventory contains post-parse artifacts",
    ),
    (
        "command",
        _stage_succeeded,
        "command-failure error disagrees with its failed invocation stage",
    ),
    (
        "command",
        _set_phase("workspace_hygiene"),
        "workspace_hygiene-failure manifest disagrees with the stages' recorded",
    ),
    ("workspace_hygiene", _presents_complete, "does not present as failed"),
    (
        "workspace_hygiene",
        _post_parse_artifact,
        "workspace_hygiene-failure inventory contains post-parse artifacts",
    ),
    (
        "workspace_hygiene",
        _mutations_rewritten,
        "workspace_hygiene-failure manifest disagrees with the stages' recorded",
    ),
    (
        # Relabelling a workspace mutation as a mere command failure would
        # hide it; a command failure cannot sit beside recorded mutations.
        "workspace_hygiene",
        _set_phase("command"),
        "command-failure error disagrees with its failed invocation stage",
    ),
    (
        # The same relabel when the mutating stage also exited nonzero: its
        # return code fits a command failure, its recorded mutations do not.
        "hygiene_exit",
        _set_phase("command"),
        "stage workspace mutations disagree with the run's failure phase",
    ),
    (
        "workspace_hygiene",
        _set_phase("parse"),
        "stage workspace mutations disagree with the run's failure phase",
    ),
    (
        # A guarded stage that exited nonzero and mutated nothing.
        "guarded_exit",
        _set_phase("workspace_hygiene"),
        "workspace_hygiene-failure manifest disagrees with the stages' recorded",
    ),
    (
        "command",
        _hygiene_fabricated,
        "manifest workspaceHygiene disagrees with the stages' recorded workspace",
    ),
    (
        "command",
        _error_timed_out,
        "command-failure error disagrees with its last invocation stage",
    ),
    (
        "workspace_hygiene",
        _error_command_dropped,
        "workspace_hygiene-failure error disagrees with its last invocation stage",
    ),
    (
        # The runner never runs a stage after one that failed.
        "review_failed",
        _earlier_stage_failed,
        "invocation stages disagree with the order the runner runs them in",
    ),
    (
        # A reviewed run cut back to its clean reviewer stage: the runner
        # stops early only at a stage that failed.
        "reviewed_parse",
        _final_stage_dropped,
        "invocation stages disagree with the order the runner runs them in",
    ),
    *[
        # A run that parsed presented as one whose stage failed: the runner
        # parses only once the last stage exited 0.
        (kind, _last_stage_exit(2, "exited_2"), PARSED_RUN_EXIT)
        for kind in ("valid", "invalid")
    ],
    *[
        # A process stage always records its exit as an int, so a parsed
        # run's last exit recorded as anything else is forged.
        ("valid", _last_stage_exit(value, name), PARSED_RUN_EXIT)
        for value, name in [
            (True, "exit_true"),
            (2.0, "exit_float"),
            ("2", "exit_string"),
            (None, "exit_null"),
            (_NO_RETURN_CODE, "exit_missing"),
        ]
    ],
    *[
        # Relabelled as a stage that runs no process, which records no
        # exit: a recorded exit is still an int.
        (
            "valid",
            _last_stage_exit("2", f"exit_string_as_{backend}", backend),
            PARSED_RUN_EXIT,
        )
        for backend in ("mock", "response_file")
    ],
    *[
        # The same holds before parsing: a codex stage records an int exit,
        # and error.command copies it.
        (
            "workspace_hygiene",
            _pre_parse_exit(value, name),
            "workspace_hygiene-failure error disagrees with its last invocation "
            "stage",
        )
        for value, name in [
            ("2", "exit_string"),
            (True, "exit_true"),
            (_NO_RETURN_CODE, "exit_missing"),
        ]
    ],
    ("command", _timed_out_not_boolean, "command.json timedOut must be a boolean"),
    (
        # A failure moved onto a stage whose own native trace shows it
        # exited 0.
        "guarded_exit",
        _trace_shows_exit_0,
        "codex_trace.json disagrees with its command.json exit",
    ),
]


@pytest.mark.parametrize(
    ("kind", "forge", "expected"),
    FORGERIES,
    ids=[f"{kind}-{forge.__name__.strip('_')}" for kind, forge, _ in FORGERIES],
)
def test_custody_refuses_a_forged_stage_failure(tmp_path, kind, forge, expected):
    out_dir = _failed_run(tmp_path, kind)
    verify_run(out_dir)
    # Re-sealing without an edit still verifies: the harness is sound.
    _reseal(out_dir, lambda *_args: None)
    verify_run(out_dir)
    _reseal(out_dir, forge)
    with pytest.raises(CustodyError, match=expected):
        verify_run(out_dir)
