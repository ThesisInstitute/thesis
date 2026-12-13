# POLICYENGINE.md — the PolicyEngine tool-call contract

The contract every ingest/forecast agent follows when it prices a **federal tax
provision** with PolicyEngine. Scope for the bills lane (issue #45): **federal,
tax only.** Do not use this path for benefit programs a bill doesn't change, for
state provisions, or for series PolicyEngine doesn't model (CPI, claims) — a
decorative microsim call is a defect.

PolicyEngine is a **model input, never ground truth.** Its output is one evidence
stream with its own error bars (static microsim differs from CBO/JCT by
behavioral and timing effects). Attach the number to the provision it prices;
never launder it into a fact.

The tool is `scripts/tools/policyengine.py`. Agents call it; auditors re-run the
logged reform through the same code and diff. "Hand-built invocation" ==
"re-run the reform in the audit log."

---

## 0. Install

```bash
uv venv .venv-tax && uv pip install --python .venv-tax -r scripts/tools/requirements-tax.txt
# (certified exact pins; separate venv — policyengine-core pins pytest<9, which conflicts with brier[dev])
```

Without the certified stack installed the API path still runs, but validation degrades to
structural-only and **says so** — an unverified run is flagged, never silent.

## 0.1 Two engines — pin the build either way

| engine | how | dataset | when |
|--------|-----|---------|------|
| **api, build-pinned** (default) | hosted service, `&dataset=<build tag>` | the build you name | **full national app-v2 metrics.** Server-side, so no local memory ceiling; baseline is cached per-dataset |
| local (`--local`) | `policyengine-us` microsim in-process | a pinned build (recorded) | household point-checks, or a **big-memory box** — a national microsim OOMs a 16 GB laptop |

Do NOT run a national microsim on a laptop: one arm of `household_net_income`
pulls the full state-by-state tree (each state's EITC spawns a population
`get_branch` clone) and peaks past 8 GB — it OOMs 16 GB. Use the API path for
economy numbers; keep `local` for validation and hand-computed household checks.

Either way, **pin the Populace build explicitly** — the hosted default lags the
current build (the published policy-85587 number is months old on an older
build), so name it:

```
POPULACE_BUILD = "populace-us-2024-buildp-sparse-rmloss100-cae8640-20260728T011454Z"  # build P (current)
```

Pass it as the API `dataset` param as the **build TAG** (the hf:// URI 400s at
the gateway). Pin the immutable tag, never `latest.json`/`main` — `latest.json`
regressed to a stale build on 2026-07-2x. `dataset` is part of the compute
cache key, so the current-law baseline is computed once per build and reused
across every reform (server-side baseline caching — no separate cache to build).

## 0.2 Certification — model version MUST match the build (the core audit)

A Populace build is certified for **one** `policyengine-us` version, named in the
build's `release_manifest.json`. Running any other version against it is an
uncertified pairing — the exact failure this lane exists to catch.

```
build P (populace-us-2024-buildp-…) certifies policyengine-us == 1.764.6  (+ core == 3.26.11)
```

`policyengine-us==1.784.3` (the newest wheel) has **no released certified build**
— the model advanced past the latest certified data. So to price on build P,
install **1.764.6**, not the newest. The tool enforces this, fail-closed:
`certification_note` certifies a run only when ALL of these hold, and every
refusal says which failed.

1. The build's release manifest, read at the build's own revision of the
   dataset repo (`pe.manifest_url`; never `main`, where the file can move or
   vanish), is reachable, is strict JSON (no repeated key, and no `NaN`,
   `Infinity` or `-Infinity`, which Python's parser otherwise accepts), declares that build
   (`build.build_id`), and its
   `compatible_model_packages` names `policyengine-us` exactly once, alone,
   pinned with `==` (no range, wildcard, `===` or joined specifier). Its
   `compatible_core_packages`, when present and non-empty, must likewise name
   `policyengine-core` exactly once with an exact pin. A malformed list, an
   explicit `null`, a range or another package's entry refuses certification;
   it never reads as "no constraint". Only an absent key or an empty core list
   leaves core unconstrained. Pins are compared as written: `==v1.764.6` is
   refused, since the running version is measured without the prefix.
2. The running `policyengine-us`, **measured** in the process that computed
   (package metadata there, `pe.runtime_stack()`), equals that pin. A driver's
   own pin constant is what it asked the installer for, not what ran, and
   never counts.
3. The measured running `policyengine-core` equals the manifest's core pin,
   when the manifest names one.
4. The reform was validated against that same running model
   (`validated_against == "policyengine-us@<running>"`). A reform checked on
   another version can name a parameter the running model silently ignores.

```python
pe.certification_note(build, running_version,
                      running_core_version=core, validated_against=param_source)
# -> {"certified": False, "warning": "UNCERTIFIED PAIRING: build certifies
#     policyengine-us==1.764.6, running 1.784.3. Install the certified version. ..."}
```

`compute_block` carries this `certification` block on every run against a
pinned dataset; a run with no dataset carries `null`, which certifies nothing.
A run that did not complete (status `error` or `pending`, such as a reform that failed
validation) certifies nothing, whatever its stack. A run whose
`certification.certified` is false is **inadmissible** for a published number.

**On published pages.** The bill page passes every compute row through one gate,
`isPublishableCompute` (`site/src/lib/compute-publishability.ts`; its Python
mirror is `publishable_compute_row` in `scripts/tools/attach_compute.py`, and both
are pinned to `tests/fixtures/compute_publishability_cases.json`). A row that is
not certified, or whose certification disagrees with the row's own versions,
validation or build, still lists: model, model version, build, engine, an
"uncertified pairing" chip, a reason, and the reform. It shows **no figure**
from the run: no stats, no summary, no note. The reason is one of a fixed set
of sentences, chosen by comparing the record's fields; no text from the record
(its warning included) is shown there, since any string could be hand-filled
with a figure. When the certification pins no core version, the core it
measured must still equal the row's recorded core whenever either is recorded.

The card shows a record field only in a fixed shape, never as free text: model
(lowercase words joined by hyphens), model version (three dot-separated
numbers), build and engine (letters and digits joined by hyphens or
underscores). The reform panel shows a reform only if it is a parameter reform:
parameter paths to date periods to a finite number or a boolean. Anything else
shows as "unrecognized model", is left out, or reads "Not shown: the record's
reform is not a parameter reform."; such a reform also withholds the row, with
that reason. No shape admits a space, `$`, `%`, `−` or a decimal point outside
a version number, so a figure as the page writes one (−$1.83B, 6.5%) cannot
reach a withheld card. A bare integer inside an identifier still can; that is
a known limit. A test fills every string of a withheld row, the reform
included, with a figure-shaped sentinel and requires that none reaches the
card. `attach_compute.py` refuses a row outside these shapes, so the record
holds them too, and every committed row must equal a registered row
type-strictly and verify on its own. There is no "claimed-tier" display for a
model number. Both gates require every provenance field they compare to be a
JSON string, since numbers and booleans compare and format differently in
Python and JavaScript; a shared grid of non-string values pins that, and a
shared shape grid pins the shapes.

**Certified is not the bill.** Certification says the run is the certified model
on its build. It does not say the run priced the bill. A row whose reform is not
the bill's text (a proxy) carries `publication_hold: "reform_mismatch"`, and
both gates withhold any row with a non-null hold. Its card shows a "publication
hold" chip and the reason "The modeled reform is not the bill's text."; no
figure shows. `attach_compute.py` decides the hold, not a hand: `STATUTE` holds
each provision's reform as the bill text encodes it. No row, certified or
not, attaches to a provision without an entry; a row carries the hold exactly
when its reform is not that entry; and no other hold value attaches. S.3596 is
the case that set this rule. §2 sets the refundable phase-in threshold to $1,
and both archived build-P runs priced $0. The two are not equivalent: a family
whose phase-in binds gets up to $0.15 less under $1. That is $0.15 at $4 of
earnings ($0.60 against $0.45, which a whole-dollar return rounds to $1
against $0), and less at either end of the phase-in: $0.075 at $0.50, and
$0.05 at $11,334 with one child, where the refundable cap binds. So the row is
held until a run of the bill's own reform replaces it.

**In the record.** Certification is never typed by hand: `attach_compute.py`
checks every row of the provision as it will be written, the rows it keeps
included, and writes the file only if it serializes as strict JSON. Every row
must have the card's shapes, a JSON-boolean `certified`, and finite numbers
throughout (`1e309` parses as infinity and is refused). A row that claims
`certified: true` must be grounded: `GROUNDING` names its run's economy and
compute-row artifacts, plus its sweep artifact when the row shows a ten-year
figure or window, matched to the row by model, reform, year and dataset. That
match, and the in-place replacement of a re-attached row, use the same
equality as every other comparison: a boolean is never a number, and an
integral float is the integer it equals. An ungrounded certified row is
refused; an ungrounded uncertified row may attach, unverified, and its page
withholds every figure. A grounded row is verified against those artifacts as
one run (`_verify_row`):

- Identity fields compare type-strictly (a boolean is never a number). The
  row's model, data, versions, `param_source`, engine, reform, year, region,
  status and certification must equal the compute-row artifact's. Any other
  field the row carries must equal the compute-row artifact's copy (such as
  `baseline_policy_id` or `provision_title`), be a checked figure or window,
  or be one of the prose fields `result_summary`, `note` and `source`. A field
  in none of these is refused.
- The economy and sweep artifacts carry the row's data, reform, engine and
  measured stack, validated in the container against the model that ran, with
  no validation problems. The economy artifact is for the row's year, and its
  arithmetic holds: budgetary impact is tax revenue less benefit spending, and
  child-poverty change and percentage follow from the baseline and reform
  rates. Its figures equal the compute-row artifact's to float noise.
- The sweep, when the row needs one, carries the row's certification and
  covers ten consecutive years that include the row's year. Each year's entry
  has exactly the recorded fields, every one a finite number, and the same
  budget arithmetic. The years re-sum to the total. Its
  entry for the row's year equals the economy artifact field by field.
- Every figure is a finite number (never `inf`, `NaN` or a boolean), and each
  figure the card shows (single-year and ten-year impact, child poverty,
  people gaining) matches its artifact within transcription rounding: money
  1e-4 relative, shares 5e-5 absolute. The ten-year window label must be the
  sweep's first and last years.

What this guards against is drift (a hand edit, a stale transcription) and
mis-pairing (artifacts of different runs, reforms, data, stacks, validations,
certifications or years). It cannot detect all three artifacts edited
consistently, since they are the run's only record. Nor can it detect one
sweep year's figures copied under another year's label, with the total moved
to match, when neither is the row's year: only the row's own year is compared
with an economy run. A test changes every field
of the row and of each artifact, one at a time, and requires a refusal except
for a declared list of fields that the page never shows and that no other
artifact records: the economy's deciles, inequality, other intra-decile shares,
all-person and deep child poverty, and household totals; the sweep's state-tax
and child-poverty figures for years other than the row's; the compute-row
artifact's policy ids, caveat, provision title and summary; and the row's
prose. The Modal driver also refuses to record a container result for another
reform, year or build, one whose validation reported problems or did not
check parameter existence, and one whose measured stack differs from the
reproduced archive run's. The tests require every committed row to be a
registered, verified one, and every row to price its `STATUTE` reform or
carry the hold.

## 0.3 Where the national microsim runs — Modal, not a laptop

A national `calculate` OOMs a 16 GB box. Run it on **Modal** (PolicyEngine's own
sim substrate) with the certified stack pinned — see
`scripts/tools/modal_economy.py`: a 32 GB function that installs
`policyengine-us==1.764.6` + `core==3.26.11`, prices the reform on build P, and
returns the full app-v2 metric set (budget, poverty by group, deciles,
winners/losers, inequality). The audited wrapper ships into the container:
before any microsim the container measures its own installed versions
(`pe.require_runtime_stack`, which refuses on any mismatch with the pins) and
validates the reform against that running model, and the result reports those
measured versions and that validation — which is what certification checks.
The local preflight validation is never recorded. Single year:
`modal run scripts/tools/modal_economy.py::main` (set `PYTHONIOENCODING=utf-8`
on Windows or the CLI's `✓` crashes cp1252). Ten-year sweep:
`modal run scripts/tools/modal_economy.py::sweep` — one container per year in
parallel; the sweep refuses unless every container measured the same stack, and
records its own certification.

PyPI no longer serves `policyengine-us==1.764.6`, and no git tag names it
(checked 2026-12-13). Commit `92e6052d` of PolicyEngine/policyengine-us
declares that version, so the image and `requirements-tax.txt` install it from
GitHub's archive of that commit. Its dependencies are not pinned, so an image
built today can differ from the one behind the archived runs. Each entrypoint
therefore re-runs the archived 2026 run in the same batch and records nothing
unless the result, as it would be written to JSON (the container's integer
decile keys become strings), equals `buildP-economy-2026.json` exactly, field
by field and type by type, and the bill's own run measured the same stack and
validation as that re-run. The driver prices S.3596 as written ($1) and writes
`buildP-statutory-*.json` and `compute-row-statutory-2026.json`, never over the
archived proxy artifacts.

Capture rules for compute drivers (each violated once on 2026-07-31; both
failures were recoverable only because results print before any file write):
- capture FULL stdout to a file — never pipe the driver through
  `tail`/`head`/`grep`, which silently truncates the only copy of the results;
- write artifacts to absolute, `__file__`-anchored paths (`modal run` cwd is
  not guaranteed);
- print the complete result JSON before writing files;
- when assembling rows from logs or backfills, re-sum against the original
  run's printed total — deterministic microsim means the match must be exact.

---

## 1. The reform dict

A reform is a flat map of **parameter path → {date-range → value}**:

```json
{ "gov.irs.credits.ctc.refundable.phase_in.threshold": { "2026-01-01.2100-12-31": 1 } }
```

Rules:
- **Encode the bill's text, not a value that seems economically the same.**
  S.3596 sets a $1 threshold; a $0 encoding is a different reform (§0.2,
  "Certified is not the bill"). Register the encoding in `STATUTE`
  (`scripts/tools/attach_compute.py`); a row that prices anything else is held.
- **Parameter paths are not free text.** Every path must exist in
  `policyengine-us`. Find it — do not guess — with:
  ```bash
  python scripts/tools/policyengine.py validate '<reform-json>'
  ```
  or by inspecting the model tree (`CountryTaxBenefitSystem().parameters`).
- **Date ranges are `YYYY-MM-DD.YYYY-MM-DD`.** No bare years (`"2026"` is
  invalid). Use the provision's statutory effective window.
- **Values are numbers or booleans.** `in_effect`-style switches are booleans;
  dollar/percent parameters are numbers. Strings are always wrong.
- **Bracketed parameters** (`...max[0].amount`) address one bracket; validate
  against the model, which knows the scale.

### Why validation is mandatory (the failure mode this lane exists to catch)

The public API **does not validate**. `POST /us/policy` returns `201` with a
policy id for an **invented parameter** and for a **string where a number
belongs**; the economy run then silently ignores the bad key and returns a
number that looks fine and prices *nothing*. So:

> **An agent MUST validate a reform before it runs it.** A run whose reform did
> not pass `validate` (against `policyengine-us`, not the API) is inadmissible.

`validate` reports its source — `[policyengine-us@1.784.3]`, `[metadata-api]`,
or `[structural-only]`. Only the first is a full existence check.

---

## 2. Years, region, baseline

- **Region:** federal ⇒ `region=us`. Never a state region for a federal score.
- **Baseline:** current law ⇒ policy id **2** (`CURRENT_LAW_ID["us"]`). The tool
  fills this in; don't hand-pick a baseline.
- **Years:** always pass an explicit `time_period`. Tax provisions are scored
  **per year**; sweep the standard federal **10-year window (2026–2035)** for a
  budget number, and report the years you actually ran. Do not extrapolate a
  single-year run to a decade in your head — run the years.

---

## 3. Running it

```bash
# validate only (fast, offline with the certified stack installed)
python scripts/tools/policyengine.py validate bills/<slug>/reform.json

# full economy metrics for one year, server-side, pinned to build P (default)
python scripts/tools/policyengine.py economy bills/<slug>/reform.json \
    --year 2026 --provision "<provision title>" --out bills/<slug>/compute-2026.json

# ...pin a different build explicitly
python scripts/tools/policyengine.py economy bills/<slug>/reform.json --year 2026 --dataset <build-tag>

# local run instead (needs a big-memory box; a laptop OOMs on national data)
python scripts/tools/policyengine.py economy bills/<slug>/reform.json --year 2026 --local

# household point-check (fast, no dataset) — for hand-computed arithmetic
python scripts/tools/policyengine.py household bills/<slug>/hh.json --reform bills/<slug>/reform.json
```

Python:

```python
import sys; sys.path.insert(0, "scripts/tools")
import policyengine as pe

run = pe.economy_impact(reform, year=2026)      # server-side, pinned to build P (default), full metrics
# run = pe.economy_local(reform, year=2026)     # local alternative (needs a big-memory box)
block = pe.compute_block(run, provision_title="...")   # bill.json compute entry
```

---

## 4. What you get back — the normalized result

`economy_impact` returns an `EconomyRun`. `run.impact` is stable across
PolicyEngine versions:

| field | meaning |
|-------|---------|
| `budgetary_impact` | change in net federal balance, USD (negative = cost) |
| `tax_revenue_impact`, `benefit_spending_impact` | decomposition |
| `poverty.{all,child,adult,senior}` | `{baseline, reform, pct_change}` (SPM) |
| `deep_poverty.{all,child}` | same shape |
| `decile_average_change`, `decile_relative_change` | by income decile 1–10 |
| `winners_losers` | share gaining / losing >5%, <5%, no change |

Provenance on every run (for the audit): `engine` (local/api), `dataset` (the
pinned Populace build for local runs), `pe_us_version` and `pe_core_version`
(measured; `None` for the hosted API, whose model version is unknowable), `param_source`,
`checked_existence`, `reform_policy_id`, `baseline_policy_id`, `computed_at`.

### Status is not always "ok"

- **`pending`** — the run didn't finish inside the timeout. This is **not an
  error**: report it and **widen the forecast interval**. Never block a pipeline
  waiting silently, and never treat a pending run as zero impact.
- **`error`** — validation failed or the API errored; the message says which.

---

## 5. Attaching the result to the provision

Emit the `bill.json` `compute` block (schema from plan #43) and attach it to the
provision it prices — never to the bill as a whole:

```json
{
  "model": "policyengine-us",
  "reform": { "...": {"...": 0} },
  "year": 2026,
  "region": "us",
  "reform_policy_id": 0,
  "baseline_policy_id": 2,
  "status": "ok",
  "budgetary_impact": -1600000000,
  "result_summary": "2026: budgetary impact -$1.6B, child poverty -0.4% (PolicyEngine static, region=us)",
  "provision_title": "...",
  "caveat": "Static microsim; differs from CBO/JCT by behavioral+timing effects."
}
```

`compute_block(run, provision_title)` builds this for you.

---

## 6. The audit trail

Every `economy_impact` call writes a record to `bills/compute-log/` (reform,
ids, param source, pe_us version, result summary, timestamp — everything but the
multi-MB raw payload). Re-running the logged reform reproduces the run: same
reform + same `pe_us_version` ⇒ same number. That reproduction **is** the audit.

Cross-check tiers, strongest first:
1. **Parameter existence** — `validate` against `policyengine-us`.
2. **Household arithmetic** — `household` on a hand-computed case (offline, exact).
3. **External anchor** — compare the economy number to published scores
   (JCT/CBO, Tax Foundation, Urban, TPC, Yale Budget Lab). Agreement within the
   expected static-vs-official band corroborates the calibration; a large gap is
   an INVESTIGATE, not a silent pass.

See `scripts/tools/CHECKLIST.md` for the passing examples.

---

## 7. Calibration caveat (do not skip)

Static PolicyEngine microsim ≠ official score. Keep a stored ratio/additive prior
from past PolicyEngine-vs-official comparisons and show the adjustment as a math
step. A cell whose **resolution source is an official score** (a CBO/JCT number)
must forecast the *official* number, not the raw microsim — the microsim is an
input to that forecast, with the calibration adjustment applied explicitly.
