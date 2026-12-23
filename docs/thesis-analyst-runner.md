# Thesis analyst runner

`scripts/run_thesis_analyst.py` is the local Axiom-style runner for forecast
cells. It turns a target spec into a complete run directory, then feeds the
validated cell into the existing spawned-cell converter.

Before changing the runner, read [`docs/thesis-vision.md`](thesis-vision.md).
The runner exists to make agent-only public-data forecasts reproducible:
prompt, command, stdout/stderr, raw response, normalized forecast, validation,
manifest, and later score should remain linked.

Scheduled docket runs preregister their target contracts before invoking this
runner. `scripts/register_targets.py` fixes the data-point identity, unit,
value scale, source adapter, source series/field/table, transform, release
policy, and expected release window in a canonical-hashed
`records/targets/*.json` snapshot. The normalized cell must retain the bound
`dataPointId` and unit and use the bound source host; the analyst still writes
the precise first-print rule within that binding.

Scheduled rolls use `thesis_target_registration_v2`: a privileged workflow job
captures `registeredAtUtc`, commits and pushes the canonical snapshot before any
analyst code runs, then binds the target and run record to the snapshot's
introducing `registrationCommit`. The contract hash excludes the operational
timestamp; protected Git ancestry and the later RFC 3161 record witness provide
the timing evidence. Publication accepts only data artifacts and regenerates
all TypeScript with trusted checkout code.

Prospect proposals follow the same registration boundary even though the
proposals themselves are untrusted. The prospect workflow mines gaps and asks
Codex for candidates in a read-only job, then a separate privileged job
revalidates the proposal schema, denylist, registry/catalog uniqueness, and
resolver bindability before it creates and pushes any v2 registration. Analyst
generation checks out that exact registered SHA. Records and trusted generated
TypeScript land together only after full bundle, chain, custody, test, and build
validation.

## Strategy comparison workflow

Ladder and median-of-three comparison runs attach to existing published cells;
they never create target registrations or forecast wave modules. Dispatch them
through `.github/workflows/strategy-docket.yml`. Its trusted selector binds an
open published target set to an exact source SHA and a GitHub-server-witnessed
selection artifact. The unprivileged job runs a reviewed ladder and/or three
independent fast rollouts, then derives median3 without another model call. The
publisher accepts only the exact suite inventory, checks every claimed run time
inside the witnessed select-to-publish window, verifies custody, and regenerates
`site/src/data/thesis-strategy-comparisons.ts` from every indexed strategy
suite on disk.

Selection targets mirror the registered contract's date fields exactly:
`resolutionDateBasis`, `resolutionDate` and the top-level
`expectedReleaseWindow` appear only when the registration snapshot binds them,
which is what the publisher's registration projection check requires of every
batch target. The published forecast's resolver date rides separately as
`publishedResolutionDate`: the selector orders and gates open targets by it,
the runner pins each comparison cell's `resolutionDate` to it, and the
publisher requires every new comparison cell to carry it. Before 2026-09-20
the selector copied the published date into `resolutionDate`, which the
projection check rejected for every release-calendar contract (Actions runs
35524670779 and 35525381224); the selector now runs that projection check
itself so an ineligible target fails in the free select job.

New median3 records use timestamp-first run directories and custody inventory
v2. Their custody root commits the local derived distribution and cell plus
exactly three distinct, verified constituent custody roots. The July 8, 2026
median records predate this contract and remain narrowly classified as
legacy-incomplete; new publication bundles cannot use that legacy shape.

Never push locally generated strategy records or a partial strategy TypeScript
file to `main`. The CI selector and publisher are the publication authority,
and whole-corpus regeneration prevents a later suite from dropping an earlier
wave.

## Subscription-backed Codex run

Use the native Codex path for local GPT-family runs. It follows the same
pattern as Axiom Encode: prefer the Desktop-bundled Codex CLI, create a
temporary `CODEX_HOME` with subscription auth symlinked in, ignore user config,
run `codex exec --json`, capture the last assistant message, and persist the
full JSONL event stream as activity artifacts.

```bash
python3 scripts/run_thesis_analyst.py \
  --series ons.labour.unemployment_rate \
  --period 2026-Q4 \
  --codex-model gpt-5.5
```

Use `--no-codex-search` for reviewer-like runs that should not fetch new
evidence, `--codex-sandbox` to change the execution sandbox, and
`--codex-reasoning-effort` to change the Codex reasoning-effort config.

## Network-enabled Codex runs

The default read-only sandbox denies ALL sockets: `curl` inside it exits 6
(could not resolve host) before any HTTP happens, and no config restores
network under read-only. The hosted `--search` web tool is not a substitute
for data APIs — it cannot fetch raw JSON from CDN-fronted agency endpoints
(for `data.census.gov/api/access/...` it fails with "Cache miss"), and
`api.census.gov` now requires an API key outright. The 2026-07-24 broadband
incident showed what happens when a run's contract demands fetched numbers
that its tools cannot fetch: four consecutive runs narrated live fetches
while inventing the values. The invented 65+ broadband series
(79.4/81.6/83.5/84.8 for 2021-2024) matches neither the ACS 1-year file
(83.1/84.8/86.5/88.2) nor the 5-year file (78.6/80.6/82.6/84.6), and its
"fetched" raw counts are wrong by up to 2.3 million — so this is
fabrication, not a vintage mix-up, and no vintage-only rule would have
caught it. The spawn-time history anchors did.

For targets whose official source is such an endpoint, run with:

```bash
python3 scripts/run_thesis_analyst.py \
  --series census.acs.broadband_subscription_65_plus.share \
  --period 2025 \
  --codex-model gpt-5.5 \
  --codex-sandbox workspace-write \
  --codex-network
```

`--codex-network` adds `sandbox_workspace_write.network_access=true` to the
Codex invocation (recorded in `command.json` with `networkAccess: true`) and
injects a fetch-honesty note into the fast/full prompt: fetch with
`curl -sS`, read values only from the echoed response, and fail honestly if
a fetch fails. Because workspace-write also makes the checkout writable, the
runner guards the workspace around every network-enabled agent stage. It
fingerprints the run directory and the git tree before the stage, and fails
the run on any mutation beyond the agent's own last-message file
(`workspaceMutations` in the stage's `command.json`, `workspaceHygiene` in
`manifest.json`, and a `workspace_hygiene` failure; see
[Failed runs](#failed-runs)). A reviewed run stops at the first stage that
mutates the workspace. The run-directory fingerprint covers bytes, permission
bits and link counts, and sees links, directories and special files. It does
not cover macOS file flags or ACLs: a stage that locks the run directory with
them makes the runner's next write there fail, and the run ends with no record
(see [Failed runs](#failed-runs)).

The run directory belongs to the runner, so after such a stage the guard
rebuilds it before anything reads or writes it. It moves the stage's directory
aside, makes a fresh one, and writes back the runner's own artifacts and the
stage's last message if that is a plain file. Every step works relative to the
run directory's parent, which the runner opened before the stage, and refuses
to follow a link. A link the stage planted, below the run directory or in its
place, is therefore never written, removed or chmodded through. The guard also
records every entry the lookup of the run directory's parent passes through,
as the kernel looks it up: each component as `lstat` sees it, each link's
target with the entries it leads through, and `..` taken from the directory
reached so far rather than collapsed in the text. The walk must end at the
directory the guard opened. A stage that renames, replaces or re-points any
entry on that path, even with a link back to the same directory, changes it.
Once the stage's tree is moved aside, the rebuild is written under a temporary
name and renamed into place, so the run directory's path holds either nothing
or the whole rebuild: the runner's pre-stage artifacts and the stage's last
message if that is a plain file. If the run directory cannot be rebuilt, or
the stage's tree cannot be removed once it is, the runner writes nothing more,
exits 1 and emits no new manifest. Here the stage's tree is whatever the stage
left at the run directory's path: the directory, or a link or file that
replaced it. What is left depends on where the rebuild stopped:

- The path to the run directory changed, or a pre-stage artifact cannot be
  restored: nothing is moved, so whatever the stage left stays where it left
  it, and the error names none of it.
- The stage's tree cannot be moved aside: the error says it is left in place
  at the run directory's path. If the runner could not even look up that path,
  the error says so rather than naming a tree.
- A write while rebuilding failed (or any other error after the stage's tree
  was moved aside and before the rebuild was renamed into place): the run
  directory's path holds nothing. The error names the stage's tree beside it,
  if the stage left one, and a partial rebuild the runner could not remove.
- Only the stage's tree could not be removed: the error says the run
  directory was rebuilt, and names the stage's tree beside it. If removal
  stopped partway, that holds what is left of the tree, with deeper
  directories moved up under `.flat-*` names.
- The runner was killed by a signal or interrupted while rebuilding: nothing
  is named (an interrupted runner still tries to remove a rebuild not yet in
  place), and the path holds the stage's tree, nothing, or the whole rebuild,
  depending on when. Look for `.<run>.stage-*` and `.<run>.build-*` beside the
  run directory.

Removing the stage's tree also removes anything the stage moved into the run
directory from elsewhere in the checkout. The violations name the paths the
guard saw change and quote no file's contents. Of the files in the stage's
tree, the rebuild keeps only a plain last message. A failed rebuild leaves the
stage's tree on disk, or what is left of it if its removal stopped partway, as
above.

The guard has limits. The runner stops the Codex process, not processes the
stage left running, so such a process can change the run directory after the
guard's post-stage check; it can also put a FIFO where the runner next opens a
file, and the run then never ends. Such a process can also change what is at
the run directory's path, or the names beside it, while the rebuild runs, and
the rebuild's error can then name something that is not there or miss
something that is. The walk fails closed where it cannot follow the kernel: a
parent path longer than the system allows once links are expanded, or
(untested) a `..` straight after a macOS firmlink, makes the run end unsafe
before the stage starts. While the stage runs, the runner reads the
last-message file only if it is a regular file no larger than the run
directory read limit (256 MiB), and stops reading there.

Apart from the run directory, the names the rebuild uses beside it, and what
the stage moved into the run directory, the rest of the checkout is the
operator's, and the guard and the rebuild change nothing else in it apart from
git's own index, which the guard's `git status` may refresh. Custody inventory
v2 independently rejects unreferenced files at promotion. Ladder modes keep
their sealed contracts and do not gain the prompt note; the flag is for
fast/full lanes only.
Codex runs default to the read-only sandbox and may inspect local repo context
when useful, including prior run manifests, activity artifacts, generated
comparison data, prediction packs, ledger targets, docs, and tests. The prompt
treats that context as optional: agents should use it when it improves an
update or resolver, but they are not required to inspect prior traces for every
target.

`--command` remains available for non-Codex agents or custom experiments. The
command may reference `{prompt_path}` and `{repo_root}` and receives the prompt
on stdin:

```bash
python3 scripts/run_thesis_analyst.py \
  --series ons.labour.unemployment_rate \
  --period 2026-Q4 \
  --command "codex exec -C {repo_root} -"
```

Agent commands default to a 600 second timeout. Use `--timeout-seconds` to make
smoke tests shorter or longer. A `--command` agent that times out (exit 124)
writes `command.json`, `stdout.txt`, `stderr.txt`, `raw_response.txt`,
`error.json`, and `manifest.json` with `ok: false` and a `command` failure, even
when what it printed before the timeout would validate. A Codex stage's output
is its final message, or else the stream's last assistant message, or else the
stream's last error. A Codex stage that times out with any of these is
finished: its `command.json` records `timedOut: true` with return code 0, and
its output goes on to parsing like any other, unless its event stream cannot
be kept (see `command` in [Failed runs](#failed-runs)) or its tool evidence
fails verification (`tool_evidence`), in which case it records
`timedOut: true` with return code 1. One that stalled after a
plain-text message or error fails as `parse`, an error that embeds a JSON body
fails as `normalize`, and an intermediate message that holds a valid cell can
validate. In ticket mode, a stage that timed out after an assistant message but
before writing its final message is refused by the ticket stream binding (the
stream's last message and the empty last-message file disagree): its
`command.json` records return code 1 and the run fails as `command`. A Codex
stage that times out with none of these outputs is a `command` failure. A
`--command` agent's stdout and stderr are decoded as UTF-8, and a byte that is
not UTF-8 becomes U+FFFD, so such output is recorded like any other. Codex runs
additionally write `codex_stdout.jsonl`, `codex_stderr.log`,
`codex_events.jsonl`, `codex_last_message.txt`, and `codex_trace.json`.

When the command names a model with `-m`, `--model`, or `--model=...`, the
runner records that runtime model in `manifest.json` and in generated cell
metadata. If it differs from the agent default in `agent.yaml`, the manifest
also keeps `configuredModel` for comparison.

## Failed runs

A failed run is a record, and `error.phase` in `manifest.json` and
`error.json` says why it failed. A stage failure is recorded before the
agent's output is parsed, in this precedence:

| Phase | Cause |
| --- | --- |
| `tool_evidence` | A stage's tool evidence failed replay or native binding ([tool evidence](tool-evidence.md)). |
| `workspace_hygiene` | A guarded stage mutated the workspace. |
| `command` | A stage exited nonzero, timed out (a Codex stage only when it produced no output), could not start, or was refused by the ticket stream binding. A Codex stage also fails when its event stream holds a line Python cannot decode (an integer past its digit limit, which Codex copies from model-written tool arguments, or nesting past its stack, even in a line that turns out not to be JSON), a JSON event whose value-wise redaction gives out (plain-text redaction cannot stand in for it), or a non-JSON line that redaction would turn into something else; that stage's events are not kept, and its record keeps the timeout the runner measured. In a reviewed run, the message names the stage that failed: draft forecaster, pre-submit reviewer, or revision forecaster. |
| `parse` | The output holds no JSON cells, an empty payload, numbers custody cannot encode, JSON Python cannot decode (an integer past its digit limit, nesting past its stack), or JSON nested more than 200 levels deep. |

These records keep the prompt, the artifacts of every stage that ran, and
`raw_response.txt`, and seal nothing downstream of parsing: no parsed or
normalized cells, distribution, validation report or cells payload. A reviewed
run that stopped at its draft or review has that stage's `draft_` or
`pre_submit_review_` artifacts and no `stdout.txt`. `ok` is false and
`validation` and `cellsPath` are null. A harness failure after parsing
(`normalize`, `seal`, `validate`) keeps the artifacts its stage had written.

Apart from a runner that is killed or interrupted, a run ends with no record
only when the runner cannot, or must not, write one into its run directory:

- The guard cannot rebuild the run directory: the path to it changed during
  the stage, a pre-stage artifact cannot be restored, the stage's tree cannot
  be moved aside, a write while rebuilding failed (a full disk, or an ACL the
  stage left on the parent), or the stage left a tree the runner cannot remove
  (the run directory is then rebuilt, but the run still ends here). The runner
  writes nothing more and prints `run directory unsafe after agent stage: …`.
  Once the rebuild has started, the message names what is left: the stage's
  tree, in place or beside the run directory, and any partial rebuild beside
  it, or it says the run directory could not be looked up. See the guard
  paragraph above for each case.
- The guard cannot fingerprint the run directory before a guarded stage: an
  earlier stage took read permission from its parent, say. The runner prints
  `run directory unsafe after agent stage: run directory could not be
  fingerprinted before agent stage: …`.
- The runner's own read or write in the run directory fails, as file flags or
  ACLs the guard does not fingerprint, or a full disk, can make it. The runner
  prints `run directory I/O failed: …`, naming the file, and leaves what it
  had already written.

In each case it exits 1 and prints no manifest, so the batch records none and a
trusted publication refuses it (`result N lacks a registration-bound
manifest`). A write that fails partway can leave `custody_root.json` and a
truncated `manifest.json` in the run directory; no publication stages them,
because the batch never names that run. A stage can always
force this, so it is a refusal, never a validator-status mismatch. A stage that
only hides file attributes from the runner (an inherited ACL denying
`readattr`), or makes the tool-evidence spool in `TMPDIR` undeletable, does not
end the run: the runner sizes each file it wrote from the bytes it reads back,
and leaves an undeletable spool behind.

A run that reaches validation seals its cells, and its `ok` is exactly the
validation result. The publishers depend on that. `docket_publication.py` and
`strategy_publication.py` replay the validator on every sealed cells payload
and refuse the whole batch when the replay disagrees with the run's status.
A run whose stage failed used to seal `ok: false` beside cells that
validated, and that one run refused every other forecast in its batch.

Custody (`scripts/verify_custody.py`) verifies each pre-parse phase with the
parse-failure inventory and refuses a record that presents as complete or
carries post-parse artifacts. It holds every analyst record to its stage
`command.json` records:

- The stages are a single forecaster, or the reviewed flow up to where it
  stopped. Every stage before the last exited 0 and recorded no mutation, and a
  reviewed run without its revision ends at a stage that failed.
- A recorded mutation means the phase is `workspace_hygiene`, or
  `tool_evidence`, which ranks above it. `workspaceHygiene`, when present, is
  exactly the stages' recorded mutations.
- A pre-parse failure's `error.command` is the last stage's return code and
  timeout flag, and is null only when that stage ran no process and recorded
  no exit.
- A `command` failure's last stage exited nonzero. A `workspace_hygiene`
  failure recorded at least one mutation.
- Any other run parsed its output, so its last stage exited 0.
- In every stage of every phase, a recorded return code is an int, and a
  stage that ran a process (`codex` or `external_command`) always records one;
  a response file or mock records none. A recorded timeout flag is a boolean.
  A Codex stage's native trace (`codex_trace.json`), when it records an
  effective exit (`effectiveReturnCode`) or a timeout flag, records the same
  one as its `command.json`.

So a workspace mutation cannot be relabelled as `command` or `parse`, no
`command` failure can be moved to a stage whose own records show it exited 0
(a workspace mutation can fail a stage that exited 0), and a failed stage
cannot be presented as one that parsed. Nothing outside the run
directory binds a failed run's stage records, so a forger who rewrites all of
a stage's records and reseals the custody root can still move its failure, for
example by cutting a reviewed run back to its draft. Custody does not check
`error.message`, the runner's description of the failure. Custody cannot tell a
`command` failure from a `parse` failure whose stage also exited nonzero:
records from before these rules (2026-11-18) have that shape. It does not
check whether a `tool_evidence` label matches the stage's evidence beyond
what [tool evidence](tool-evidence.md) verifies.

## Credential hygiene

Incident 2026-07-21: during an aging-wave batch, the codex agent ran
`env | rg -i 'CENSUS|API|KEY'` while hunting for a Census API key, and 18
credential env vars inherited from the interactive shell landed verbatim in
recorded trace files; GitHub push protection was the only thing that kept
them out of the public repo. The runner now enforces two independent layers,
covering the draft, pre-submit review, and final stages of both the native
Codex path and the `--command` path:

1. **Allowlisted subprocess environment.** Agent subprocesses receive only
   `PATH`, `HOME`, `TERM`, `SHELL`, `TMPDIR`, `LANG`, `LC_ALL`, `LC_CTYPE`,
   and `CODEX_HOME` (`AGENT_ENV_ALLOWLIST` in `run_thesis_analyst.py`) — an
   allowlist, never a denylist — so an env dump has nothing secret to print.
   Codex authenticates through `CODEX_HOME/auth.json` (subscription login or
   CI `codex login --with-api-key`), not env vars. A `--command` agent that
   genuinely needs another variable requires a deliberate, reviewed
   extension of the allowlist.
2. **Stream redaction before sealing.** Every captured agent stream — codex
   stdout/stderr JSONL, events, last message, `--command` stdout/stderr,
   recorded argv, and saved `--response-file` content — is redacted before any
   artifact is written. Redaction covers `NAME=value` lines and `"name":
   "value"` JSON fields with credential-shaped names
   (`KEY`/`TOKEN`/`SECRET`/`PASSWORD`), plus well-known token formats
   (`sk-ant-`, `sk-proj-`, `sk-or-`, legacy `sk-`, `ghp_`, `github_pat_`,
   `xoxb-`/`xoxp-`, `AIza`, `eyJhbGciOi` JWTs, and `AKIA`), replacing matches
   with `[REDACTED]`. JSON documents and JSONL event lines are redacted
   value-wise so they stay parseable, and clean content passes through
   byte-identical. A Codex event line that decodes but that value-wise
   redaction cannot handle fails the stage; a Codex line that is not JSON gets
   plain-text redaction and must stay not JSON. A Codex last message or a
   response document that does not decode as a whole, or whose value-wise
   redaction gives out, is redacted line by line, as `--command` output is:
   value-wise where a line decodes, and with plain-text redaction where it
   does not or where value-wise redaction of that line gives out. Plain-text
   redaction misses a credential-named field whose quotes are escaped inside a
   JSON string, and a field name or token written with a `\u` escape;
   value-wise redaction misses a secret under a duplicate key that a later key
   of the same name shadows. Because redaction happens before sealing, custody
   roots commit to the redacted bytes, and what redaction catches never needs
   a post-hoc scrub that breaks attestation.

`tests/test_thesis_analyst_env_hygiene.py` replays the incident end to end
with planted secrets and asserts both layers, including that redacted runs
still validate and pass custody verification.

## Saved-response and dry-run modes

Use a saved response when a model run happened elsewhere:

```bash
python3 scripts/run_thesis_analyst.py \
  --series ons.labour.unemployment_rate \
  --period 2026-Q4 \
  --response-file /tmp/codex-output.txt
```

Use the deterministic mock mode to test plumbing without calling an agent:

```bash
python3 scripts/run_thesis_analyst.py \
  --series test.synthetic_rate \
  --period 2030-01 \
  --mock-cell
```

## Pre-submit review loop

Use `--pre-submit-review-codex-model` or `--pre-submit-review-command` to run a
reviewer subagent between the draft and final forecast:

```bash
python3 scripts/run_thesis_analyst.py \
  --series ons.labour.unemployment_rate \
  --period 2026-Q4 \
  --codex-model gpt-5.5 \
  --pre-submit-review-codex-model gpt-5.5
```

The runner first saves the draft response, then asks the reviewer to critique
resolver clarity, base-rate discipline, time-series/model prior use, update
justification, interval calibration, tail scenarios, coherence, and leakage.
The forecaster is then rerun with the draft and critique and must include a
public `Review disposition:` reasoning step in the final JSON. The draft,
review prompt, reviewer output, revision prompt, final response, parsed cells,
validation, and manifest are all activity artifacts. Only the final forecast is
scored; the review loop is a workflow variant that can be compared against
unreviewed runs later.

The reviewer Codex path does not enable web search by default; add
`--pre-submit-review-codex-search` only when the review should fetch additional
public context. The normal review mode should judge the draft, cited evidence,
and target spec.

## Time-series model-candidate preflight

For repeated numeric public series, run model candidates before asking the
agent to make an inside-view update. The shared schema is
`thesis_model_candidate_v1`: every candidate carries point, p10/p50/p90, 80%
and 90% intervals, interval method, train cutoff, calibration_n, history, and
walk-forward score metadata when enough history exists.

```bash
python3 scripts/run_time_series_models.py \
  --target-id fns.snap.overpayment_payment_error_rate.us.fy2026 \
  --target-period FY2026 \
  --history-json '[{"period":"2024","value":9.26},{"period":"2025","value":9.28}]' \
  --models persistence \
  --round-increment 0.1
```

With enough history and the Python `experiments` extra installed, include the
first open-source adapter:

```bash
uv run --extra experiments python scripts/run_time_series_models.py \
  --target-id example.series.2026 \
  --target-period 2026 \
  --history-file /tmp/history.json \
  --models persistence,statsmodels-local-level
```

`statsmodels-local-level` uses statsmodels SARIMAX(0,1,0) with drift and
native state-space prediction intervals. If a future adapter cannot produce
native intervals, it must wrap the point forecast with conformal, residual,
panel, or fallback-prior intervals and label `intervalMethod` accordingly.

With the `stan` extra, `stanli-rw-drift-t`, `stanli-ar1-t`,
`stanli-ar1-diff-t` and `stanli-custom` (with `--stan-file`) fit Bayesian
candidates whose intervals come from posterior predictive draws
(`intervalMethod` `posterior_predictive`). Analyst runs leave them off until a
pack ablation passes; see [`stanli-candidates.md`](stanli-candidates.md).

## Activity artifacts

Native Codex stages also use the repository-owned evidence MCP server. See
[`tool-evidence.md`](tool-evidence.md) for captured source bodies, replayable
JSON extraction and arithmetic, artifact binding, and the limits of these
checks. Hosted search and model-authored tool summaries are not full response
capture.

Every run writes a directory under `records/thesis-analyst/YYYY-MM-DD/` with:

- `prompt.md`
- `command.json`
- `stdout.txt` and `stderr.txt` when a command is used
- `codex_stdout.jsonl`, `codex_stderr.log`, `codex_events.jsonl`,
  `codex_last_message.txt`, and `codex_trace.json` when `--codex-model` or
  `--pre-submit-review-codex-model` is used
- `raw_response.txt`
- `tool_evidence.json` and `tool_evidence_verification.json` for native Codex
  runs (also draft/reviewer-prefixed copies when those stages run)
- `draft_stdout.txt`, `pre_submit_review_stdout.txt`, and `revision_prompt.md`
  when pre-submit review is enabled
- `parsed_cells.json`
- `normalized_cells.json`
- `distribution.json` (the materialized 201-point scored CDF)
- `validation.json`
- model-candidate JSON from `scripts/run_time_series_models.py` when a
  repeated numeric series preflight is run
- `cells.with_activity.json`
- `custody_root.json`
- `manifest.json`

`cells.with_activity.json` carries `activityLog` refs for the prompt, raw
response, parsed/normalized cells, materialized run distribution, and
validation report. When that file is
converted with `scripts/spawned_cells_to_ts.py`, the refs land in
`predictionRun.activityLog`, then in Thesis Log run records. As of
`thesis_log_v3`, `/log.json` is a manifest and full run records are reachable
through its canonical-hashed `/log/runs/{index}.json` chunks.

`custody_root.json` is written after all activity artifacts. It contains both
raw-byte and canonical-JSON SHA-256 commitments, including a commitment to the
manifest before its root reference. The runner then performs the only final
manifest write, adding `custodyRootSha256`. Verify a run before promotion with
`python3 scripts/verify_custody.py <run-dir>`; custody-era converter inputs are
rejected if this verification fails.

New roots use custody inventory v2. Successful analyst runs always preserve
`command.json`, `stdout.txt`, and `stderr.txt`, including saved-response and
mock modes. Codex stages always preserve all five Codex trace files, even when
an individual stream is empty. The verifier rejects missing required files and
any regular file in the run directory that is not referenced by the manifest.
Roots without an inventory version remain verifiable only as
`legacy-incomplete` records.

## Convert to a generated catalog module

```bash
python3 scripts/run_thesis_analyst.py \
  --series ons.labour.unemployment_rate \
  --period 2026-Q4 \
  --codex-model gpt-5.5 \
  --write-ts site/src/data/forecast-examples/generated-thesis-agent.ts \
  --const-name GENERATED_THESIS_AGENT_CELLS
```

Generated modules should be imported into `site/src/data/forecast-cells.ts`
only after review. Do not hand-edit generated modules; rerun the agent or
replace the source artifact.
