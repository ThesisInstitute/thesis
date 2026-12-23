# stanli model candidates

Fit a Stan program in the time-series runner
(`scripts/run_time_series_models.py`) to forecast the next print and record its
posterior predictive distribution as a model candidate.
`brier/stan_candidates.py` runs the program with
[stanli](https://github.com/seantalts/stanli). stanli, by Sean Talts (BSD-3),
ships the Stan compiler, Stan Math and a NUTS sampler in one Python package, so
it runs a Stan program with no per-model C++ compile.

The runner defaults to `persistence,statsmodels-local-level`, and no agent
prompt or skill names these candidates. Before analysts use them by default, the
pack has to pass the ablation that `docs/pack-promotion.md` sets out (see
[Ablation plan](#ablation-plan)).

## Usage

Install the `stan` extra, which pins `stanli==0.25.0`:

```bash
uv run --extra stan --extra experiments python scripts/run_time_series_models.py \
  --target-id bls.cps.unemployment_rate \
  --target-period 2026-10 \
  --history-file /tmp/history.json \
  --models persistence,statsmodels-local-level,stanli-rw-drift-t,stanli-ar1-t \
  --round-increment 0.1
```

The built-in programs fit a standardized history (below) under fixed priors:

| model | process | built for |
|---|---|---|
| `stanli-rw-drift-t` | random walk with drift, Student-t steps | levels that wander, the Bayesian counterpart of `statsmodels-local-level` |
| `stanli-ar1-t` | AR(1) around a fitted mean, Student-t errors | rates and monthly changes that revert |
| `stanli-ar1-diff-t` | AR(1) on one-step changes with drift (ARIMA(1,1,0)), Student-t errors | levels whose changes carry momentum |

`stanli-ar1-t` keeps its coefficient inside (-1, 1). As the coefficient nears 1,
the fitted mean drops out and the program behaves like a random walk without
drift. On the backtest's level series other than W824RC1, its ladder scored a
lower geometric-mean CRPS than either other program's in both windows (see
[Results](#results)).

A custom program runs as `stanli-custom` with `--stan-file`. Print a
built-in to start from:

```bash
python3 scripts/run_time_series_models.py --print-stan-program stanli-ar1-t > ar1.stan
```

## Data contract

Every program receives the same data, and stanli ignores items a program does
not declare:

| name | meaning |
|---|---|
| `N` | number of prints (at least 3; `stanli-ar1-diff-t` needs 4) |
| `y` | the raw history |
| `y_loc` | the last print |
| `y_scale` | a robust scale of the one-step changes (see [Scale](#scale)) |
| `y_std` | `(y - y_loc) / y_scale` |
| `y_grid` | the increment the prints are reported on (see [Reporting grid](#reporting-grid)) |

Expose a finite scalar output named `y_next`, in raw units, and define it in
generated quantities as one draw from the next print's posterior predictive
distribution. The builder checks the output's name, shape and finite draws. It
refuses a `y_next` declared in parameters, because the R-hat check skips
`y_next`. Write a custom program in one file: the builder refuses any
`#include`, even in a comment, so the candidate JSON carries the whole program.
The builder raises a `ValueError` naming the problem when a program fails to
parse, declares data the contract does not supply, contains `#include`, omits
`y_next`, declares it in parameters, makes it non-scalar, or draws a non-finite
value.

### Reporting grid

Agencies round official prints, so a series often repeats one. Repeated prints
can make a Student-t likelihood favor scales near zero and produce a nearly
degenerate forecast. The built-in programs treat each print as the latent value
plus a rounding error, uniform on half a grid step either way (variance
`y_grid^2 / 12`). They approximate that noise by adding its contribution, from
each print a residual involves, to the squared Student-t scale.
`tests/test_stan_candidates.py` fits each built-in to a 0.1-grid series that
repeats its print in 40 of 47 changes. With the grid, every fit keeps its 5th to
95th percentiles at least 0.1 apart and passes its diagnostics. With a grid of
1e-9, which all but removes the rounding term, every fit squeezes them into less
than 0.01. The sampler can converge on such a forecast without a warning, so
don't pass a grid finer than the prints.

The runner infers the grid as `10^-d`, where d counts the most decimal places
any print shows. It first rounds the prints to 12 significant digits at the
scale of the largest, which drops float noise such as the last digits of
`0.1 + 0.2`. Whole-number prints get a grid of 1. Python callers can pass `grid=`
to `build_stanli_candidate` instead.

The builder refuses a history with a print more than 1e15 grid steps from zero,
because a float holds only about 15 significant digits. Pass a coarser grid for
such a series. Changing the unit doesn't help, since it changes the grid too.

### Scale

`y_scale` is 1.4826 times the median absolute deviation (MAD) of the one-step
changes. Two cases need a backup, since rounded series often repeat a change:

- When the MAD is 0, `y_scale` is `√(π/2)` times the changes' mean absolute
  deviation.
- When every change is equal, `y_scale` is the size of that change, or one grid
  step for a flat history.

Prints are whole multiples of the grid, so the runner compares changes as whole
numbers of steps, where float error can't make equal changes look different. It
computes the scale from the prints and again from the whole steps, and uses the
second if the two differ by more than one part in a billion. That happens when a
print has very many digits, or when a print sits off the grid. The runner rounds
each print to its nearest step, so for prints off the grid the scale is
approximate.

In the backtest below, the MAD sets the scale for 51,684 of the 52,350 distinct
training histories, and the mean absolute deviation sets it for the other 666.

The built-ins fit only `y_std` and the ratio of the grid to the scale. So when the
prints sit on the grid, the model's forecast moves with its history, and rescales
with it when the grid rescales too. Off the grid, even a shift by one step can
change how the prints round, and with it the scale and the forecast.

The sampled quantiles follow exactly only when the float arithmetic does. The
tests check a 1/8 grid, where it does: rescaling the history and the grid by a
power of two rescales every unrounded predictive quantile exactly, and shifts of
up to 1,000 move the quantiles to within `1e-9 * (1 + |quantile| + |shift|)`. On a
decimal grid, float error in the shifted prints can send the sampler down another
path, so the quantiles also move by Monte Carlo error. In one history of ten
prints on a 0.1 grid, with a scale of 0.15, a shift of 1 moved a quantile by an
extra 0.02.

## Output

A stanli candidate follows `thesis_model_candidate_v1` with `library`
`stanli`, `intervalMethod` `posterior_predictive`, and point, p10 and p90 at
the predictive median, 10th and 90th percentiles (rounded to
`--round-increment` when given, then widened to bracket the point strictly).
It adds a `posteriorPredictive` block:

- `quantiles`: 19 predictive quantiles at probabilities 0.05 to 0.95, unrounded;
- `draws`, `chains`, `warmup`, `samplesPerChain`, `seed` and `roundIncrement`;
- `standardization`: `yLoc`, `yScale`, `yGrid`, and `gridInferred`, true when
  the runner inferred the grid;
- `sampler`: divergent transitions, then, over the model's quantities that vary
  across draws other than `y_next`, the largest finite R-hat, the smallest finite
  bulk ESS (each null when the sampler reports no finite value) and the count of
  non-finite R-hats; and
- `program`: the model name, the Stan source and its SHA-256.

The builder ends the diagnostics with a `WARNING` line when the sampler reports
a divergence, an R-hat above 1.01 or a non-finite R-hat, and with another when
neighboring predictive quantiles tie, since tied quantiles can't form a ladder.
Treat a candidate with either warning as unreliable.

When walk-forward scoring is on and the history is long enough, the builder also
scores up to 24 trailing one-step cutoffs, each with the full history's
reporting grid. Otherwise `backtestScore` is null.

### Replay

The sampler seed derives from the candidate id. The id covers the target, the
model or custom program, and the history's length and last period. It doesn't
cover the history's values, so a revised history can keep its id and seed. The
same target, history, program and grid give the same draws, so a trace that
records a candidate's JSON can replay its fit:

```bash
uv run --extra stan python scripts/run_time_series_models.py --replay-stanli candidates.json
```

Replay takes the inputs from the record: the target, history, model, rounding
increment, creation time, any supplied grid and any custom program. The record
also says whether to infer the grid and whether to score the history. Replay
rebuilds the candidate from these and compares the two field by field as JSON. It
can't tell when an input was edited to another valid one that gives the same
result, such as a new creation time or a dropped score. The builder derives
everything else, such as the seed, `yLoc`, `yScale`, the sampler settings and a
built-in's source, so an edit to one of those counts as a mismatch. So does a
missing field, an extra field or a value of another JSON type. The command names
the fields that differ and exits 1 on any mismatch, and on any record or file it
can't read or refit.

Replay compares exactly, so run it with the runner and stanli versions that
built the record. The tests replay on the machine that fitted. No test compares
platforms, and the JSON records no platform.

## Publishing a stanli forecast

In fast mode, an agent publishes a point and an 80% interval. It takes the
candidate's point, p10 and p90, and Thesis seeds an `interval_anchor_v1` CDF
from them. The site rounds each CDF value to 12 significant digits, which can
merge the values of an interval that is very narrow for its level.
[Issue 477](https://github.com/ThesisInstitute/thesis/issues/477) covers the
backtest side: its scorer should refuse such a CDF as the site's does.

In ladder mode, an agent publishes a threshold ladder, and the 19 posterior
quantiles form one: the quantile values set the thresholds, probabilities 0.05
to 0.95 set the cumulative probabilities, and the ladder's own q50, q10 and q90
set the stated point and interval. Keep the thresholds unrounded, since rounding
can tie neighboring rungs, which the ladder check rejects.
`tests/test_backtest_stanli_candidates.py` runs a stanli ladder through
`ladder_validation_errors`.

## Backtest

`scripts/backtest_stanli_candidates.py` replays every series a Thesis ALFRED
adapter resolves (46 after merging unit variants of the same FRED series) in
real time:

- It downloads ALFRED vintages on the 1st and 16th of each month from 2024-06-01
  through 2026-11-01. It checks each download as it parses it, caches it only
  after that, and checks a cached file the same way.
- For each period it trains on the last sampled vintage without the period,
  reads the period's cadence from that vintage, and transforms that vintage's
  prints as the resolver does. It scores against the earliest sampled vintage
  that holds the period. Vintages are sampled twice a month, so that vintage can
  include revisions published after the first print. A period that any earlier
  sample held is never a new release, even when a later sample drops it and the
  next restores it.
- The models treat adjacent available prints as consecutive steps. In each run,
  111 training windows in 12 series contain a calendar gap: the latest vintage
  has no October 2025 print for UNRATE, U6RATE and CIVPART, and no October or
  November 2025 one-month change for the nine CPI, import price and export
  price series.
- Every arm forecasts one step ahead from the same last `--window` prints, and
  the script scores it by CRPS on the site's 201-point CDF.
  `tests/test_backtest_stanli_candidates.py` checks that the Python CRPS port
  gives the same CRPS and PIT as the site's `scoreNumericCdfDistribution`, bit
  for bit, on 120 random cases.
- The script divides CRPS by the sample standard deviation of the training
  window's one-step changes, the statistic the site's `ledgerStepDispersion`
  computes on the ledger's history. As the site does, it leaves normalized CRPS
  out when that scale is at or below 1e-12 times the window's largest absolute
  print. The site and the script round differently, so the two can differ in
  their last digits.
- Each target's sampler seeds derive from its series and period.
- The script bootstraps the 95% intervals by resampling whole series.

```bash
uv run --extra stan --extra experiments python scripts/backtest_stanli_candidates.py \
  --output-dir experiments/stanli_backtest/window60 --window 60 --walk-forward --jobs 4
```

The 36-print run passes `--window 36` and writes to `window36`.

Each forecaster runs in two shapes. Its interval arm publishes a point and an
80% interval as an `interval_anchor_v1` CDF, as a fast-mode agent does. Its
ladder arm publishes 19 quantiles as an `agent_cdf_v1` ladder, as a ladder-mode
agent does.

| forecaster | interval arm | ladder arm |
|---|---|---|
| the last print | `persistence`, with the site's 80% interval | `persistence-ladder`, with the window's one-step changes at quantiles 0.05 to 0.95 |
| the default SARIMAX random walk with drift | `statsmodels` | `statsmodels-ladder`, its Gaussian quantiles |
| each stanli program | `stanli-ar1-t` and so on | `stanli-ar1-t-ladder` and so on |
| a rule that picks one program per target | `stanli-selected` | `stanli-selected-ladder` |
| the rule without its skip | `stanli-selected-noskip` | `stanli-selected-noskip-ladder` |

`--walk-forward` adds the last two rows. For each target, `stanli-selected`
drops the programs whose diagnostics warn, then takes the one with the lowest MAE
over the training history's last 24 cutoffs, with coverage nearest 80% breaking
exact ties. The `noskip` arms keep every program. Those inner fits read the
target's training vintage and reporting grid, so they can include revisions and
precision that were not available at the historical cutoffs.

Commit 33a078aa records the three programs and their priors, specifies a
60-print backtest, and proposes choosing among programs by walk-forward MAE and
coverage for series with at least 12 prints. We made it after a pilot on four
series, about four minutes into a first full run, which stopped unfinished. A
second full run scored the three programs on both windows, and we read its
results before commit 9f3d82b9 made coverage break exact MAE ties. Commit
0fb35048 first reports both windows, and its draft skill sets the 36-print
minimum and fits the last 60 prints. We later changed grid inference and seed
derivation, added the `persistence-ladder` and `noskip` arms, and, after reading
those reruns, chose a fixed `stanli-ar1-t` for the
[draft skill](#draft-pack-skill).

### Results

Both runs cover 46 series and 1,047 targets, for periods from 2024-04 through
2026-09, and no series failed. We report each arm's geometric-mean CRPS over its
baseline's (the CRPS ratio) and its mean normalized CRPS minus the baseline's
(the difference), with 95% intervals. Each run normalizes by its own window's
changes, so compare differences only within a window. No forecast scored a CRPS
of zero, so every ratio covers all 1,047 targets.

We compare each interval arm with the site's persistence interval:

| arm | CRPS ratio, 60 prints | CRPS ratio, 36 prints | difference, 60 prints | difference, 36 prints | series beating persistence (of 46), 60 / 36 | 80% coverage, 60 / 36 |
|---|---:|---:|---:|---:|---:|---:|
| `stanli-selected` | 0.834 (0.736, 0.906) | 0.822 (0.728, 0.898) | -0.086 (-0.176, -0.026) | -0.109 (-0.224, -0.035) | 39 / 39 | 79% / 76% |
| `stanli-selected-noskip` | 0.824 (0.709, 0.906) | 0.811 (0.697, 0.899) | -0.091 (-0.193, -0.026) | -0.111 (-0.231, -0.035) | 39 / 39 | 80% / 76% |
| `stanli-ar1-t` | 0.871 (0.833, 0.909) | 0.852 (0.810, 0.893) | -0.069 (-0.113, -0.037) | -0.098 (-0.153, -0.057) | 38 / 39 | 79% / 77% |
| `stanli-ar1-diff-t` | 0.871 (0.750, 0.954) | 0.869 (0.746, 0.957) | -0.073 (-0.174, -0.009) | -0.089 (-0.207, -0.015) | 33 / 34 | 80% / 77% |
| `stanli-rw-drift-t` | 0.977 (0.925, 1.021) | 0.968 (0.906, 1.021) | -0.033 (-0.096, +0.004) | -0.051 (-0.141, +0.004) | 11 / 12 | 80% / 79% |
| `statsmodels` | 1.175 (1.066, 1.294) | 1.000 (0.929, 1.063) | -0.009 (-0.079, +0.033) | -0.048 (-0.141, +0.008) | 6 / 13 | 84% / 79% |
| `persistence-ladder` | 0.891 (0.847, 0.929) | 0.896 (0.835, 0.947) | -0.039 (-0.102, -0.001) | -0.051 (-0.140, +0.003) | 41 / 37 | 79% / 75% |
| `persistence` | 1 | 1 | 0 | 0 | | 82% / 79% |

We compare each ladder arm with `persistence-ladder`:

| arm | CRPS ratio, 60 prints | CRPS ratio, 36 prints | difference, 60 prints | difference, 36 prints | series beating `persistence-ladder` (of 46), 60 / 36 | 80% coverage, 60 / 36 |
|---|---:|---:|---:|---:|---:|---:|
| `stanli-selected-ladder` | 0.872 (0.795, 0.935) | 0.872 (0.810, 0.931) | -0.051 (-0.086, -0.016) | -0.058 (-0.094, -0.024) | 37 / 31 | 79% / 76% |
| `stanli-selected-noskip-ladder` | 0.861 (0.767, 0.934) | 0.859 (0.776, 0.930) | -0.057 (-0.101, -0.018) | -0.060 (-0.099, -0.025) | 37 / 31 | 80% / 76% |
| `stanli-ar1-t-ladder` | 0.915 (0.869, 0.967) | 0.904 (0.847, 0.971) | -0.033 (-0.065, +0.003) | -0.046 (-0.086, +0.005) | 30 / 32 | 79% / 77% |
| `stanli-ar1-diff-t-ladder` | 0.911 (0.815, 0.977) | 0.922 (0.836, 0.986) | -0.039 (-0.080, -0.003) | -0.039 (-0.075, -0.006) | 31 / 27 | 80% / 77% |
| `stanli-rw-drift-t-ladder` | 1.023 (1.011, 1.033) | 1.027 (1.015, 1.040) | +0.002 (-0.001, +0.005) | -0.001 (-0.005, +0.003) | 8 / 10 | 80% / 79% |
| `statsmodels-ladder` | 1.240 (1.139, 1.368) | 1.068 (1.030, 1.117) | +0.021 (+0.011, +0.032) | +0.001 (-0.004, +0.006) | 7 / 12 | 84% / 79% |
| `persistence-ladder` | 1 | 1 | 0 | 0 | | 79% / 75% |

We also compare the selection rule's arms on the same targets with
`stanli-ar1-t` and with the rule without its skip:

| comparison | 60 prints | 36 prints | 60 prints, without W824RC1 | 36 prints, without W824RC1 |
|---|---:|---:|---:|---:|
| `stanli-selected-ladder` over `stanli-ar1-t-ladder` | 0.952 (0.855, 1.017) | 0.965 (0.874, 1.025) | 1.000 (0.978, 1.023) | 1.008 (0.984, 1.032) |
| `stanli-selected` over `stanli-ar1-t` | 0.957 (0.866, 1.016) | 0.966 (0.878, 1.022) | 1.001 (0.982, 1.022) | 1.008 (0.988, 1.027) |
| `stanli-selected-ladder` over `stanli-selected-noskip-ladder` | 1.012 (1.000, 1.036) | 1.016 (0.999, 1.049) | 1.001 (1.000, 1.002) | 1.000 (0.999, 1.002) |
| `stanli-selected` over `stanli-selected-noskip` | 1.012 (1.000, 1.036) | 1.014 (0.999, 1.045) | 1.001 (1.000, 1.002) | 1.000 (0.999, 1.001) |

`persistence-ladder` scores 0.891 (0.847, 0.929) against the site's persistence
interval with 60 prints and 0.896 (0.835, 0.947) with 36, though its 36-print
difference interval reaches zero. Before it adjusts tied rungs, its median adds
the window's median change to the last print, so it also follows a trend. Against that stronger baseline,
`stanli-ar1-t-ladder` scores 0.915 (0.869, 0.967) with 60 prints and 0.904
(0.847, 0.971) with 36. Its difference intervals reach zero in both windows:
-0.033 (-0.065, +0.003) and -0.046 (-0.086, +0.005).

`stanli-ar1-t` gains most on percent changes. Against `persistence-ladder`, its
ladder scores 0.845 on the 20 percent-change series with 60 prints and 0.807
with 36. On the 24 level series other than W824RC1, it scores 0.955 and 0.965,
`stanli-ar1-diff-t-ladder` scores 0.964 and 0.982, and
`stanli-rw-drift-t-ladder` scores 1.010 and 1.020.

W824RC1, Medicare benefits at a seasonally adjusted annual rate, moves by a
near-constant step. In the November 1, 2026 ALFRED vintage, its last 60 monthly
prints rise by an average of $7.6 billion each month, and in 54 of 58
consecutive pairs of monthly changes, the two changes differ by $0.5 billion or
less. `stanli-ar1-diff-t` can learn to repeat the last change, and there it
scores 0.056 of persistence's CRPS with 60 prints and 0.051 with 36, while
`stanli-ar1-t-ladder` scores 1.57 and 2.06 times `persistence-ladder`'s.
`stanli-selected` used `stanli-ar1-diff-t` on 18 of the series' 24 targets with
60 prints and 15 with 36.

That one series supplies the rule's whole lead over `stanli-ar1-t`. Without it,
the paired ladder ratio moves from 0.952 to 1.000 (0.978, 1.023) with 60 prints
and from 0.965 to 1.008 (0.984, 1.032) with 36. The rule picked a program other
than `stanli-ar1-t` on 547 of the 1,047 targets with 60 prints and 567 with 36,
and off W824RC1 those picks gained nothing on net. W824RC1 also supplies the
rule's edge on the difference, where its ladder beats `persistence-ladder` in
both windows, with intervals of (-0.086, -0.016) and (-0.094, -0.024). Without
W824RC1, `stanli-ar1-t-ladder` scores 0.904 (0.862, 0.947) against
`persistence-ladder` with 60 prints and 0.887 (0.837, 0.939) with 36. Its
differences then fall to -0.046 (-0.072, -0.026) and -0.065 (-0.093, -0.039),
against -0.040 (-0.070, -0.011) and -0.048 (-0.078, -0.018) for the rule's
ladder.

The skip changed the rule's pick on 13 targets with 60 prints and 16 with 36.
In the ladder arms, the rule with the skip scores 1.012 (1.000, 1.036) times the
rule without it with 60 prints and 1.016 (0.999, 1.049) with 36. W824RC1 holds 6
of the 13 changed picks and 9 of the 16, and nearly all of the gap: without it,
the ratio falls to 1.001 and 1.000. There `stanli-ar1-diff-t` warned on 6
targets with 60 prints and 9 with 36, and it still forecast best of the three
programs on 6 and 8 of them. On every one, the skip moved the rule to
`stanli-rw-drift-t`.

`stanli-ar1-t` forecast worse where its sampler warned, and `stanli-ar1-diff-t`
forecast better. With 60 prints, `stanli-ar1-t` warned on 22 targets across 11
series. There its ladder scored 0.894 against persistence and
`persistence-ladder` scored 0.842, against 0.814 and 0.892 on the other 1,025
targets. With 36 prints, it warned on 25 targets across 14 series, where its
ladder scored 0.953 and `persistence-ladder` 0.914, against 0.807 and 0.895 on
the other 1,022. `stanli-ar1-diff-t` warned on 10 targets with 60 prints, 6 on
W824RC1 and 4 on W055RC1 (personal current taxes), and on 13 with 36: 9 on
W824RC1, 3 on W055RC1 and 1 on A191RL1Q225SBEA (real GDP growth). It scored
0.183 of persistence's CRPS on its warned targets against 0.884 elsewhere with
60 prints, and 0.150 against 0.888 with 36. `stanli-rw-drift-t` warned on 2 targets with 60 prints, both on
CUSR0000SEHA, and on none with 36. Every warning came from the sampler, none
from tied quantiles, and at least one program fit cleanly on every target in
both windows.

The default `statsmodels` candidate's score moves with the window, and the
stanli arms' scores barely do. `statsmodels` scores 1.175 against persistence
with 60 prints and 1.000 (0.929, 1.063) with 36. On A063RC1, government social
benefits at a seasonally adjusted annual rate, its 60-print ratio reaches 3.73.
That series jumped from $3,235.1 billion in March 2020 to $6,397.7 billion in
April, and from $4,157.0 billion in February 2021 to $8,134.5 billion in March.
Of its 24 targets' 60-print windows, 17 contain the 2021 jump, seven of those
also contain the 2020 jump, and the other seven contain neither. The 36-print
windows start after both jumps, and with 36 prints its ratio falls to 0.837.
With 60 prints, `statsmodels` covered all 24 A063RC1 targets, and the stanli
programs scored 0.79 to 0.85. On the 97 targets whose 60-print window starts in
July 2021 or later, `statsmodels` scores 1.019, and its 60-print ratio falls
from 1.305 in the earlier half of the period to 1.061 in the later half. No
stanli arm's ratio moves by more than 0.02 between windows, and with 60 prints
`stanli-ar1-t` scores 0.886 and 0.857 in the two halves.

`stanli-ar1-t`'s 80% intervals run narrow on levels. With 60 prints they cover
73% of level targets and 87% of percent-change targets, against 77% and 88% for
persistence's interval. With 36 prints they cover 71% and 83%, against 73% and
87%.

When we drop any one series, `stanli-ar1-t-ladder` scores between 0.904 and
0.927 against `persistence-ladder` with 60 prints and between 0.887 and 0.916
with 36. `stanli-selected-ladder` scores between 0.864 and 0.904, and between
0.865 and 0.894.

### What the results leave open

- The backtest compares models and leaves agents untested. The analyst's prompt
  tells it to anchor on the strongest benchmark and move off it only with current
  evidence, so these gains need not carry over.
- The backtest covers target periods from April 2024 through September 2026.
- The series overlap (CPI and PCE price indexes, BEA benefit lines, consumer
  credit). The bootstrap resamples each series independently, so when paired
  score differences move together across related series, its intervals can be
  too narrow.
- We compare 14 arms over two windows with no multiple-comparison correction,
  and we chose every subset above (W824RC1, the warning split, the period
  halves, the late windows and the transforms) after reading the full runs'
  results.
- Persistence here reads the same window of ALFRED prints as the other arms,
  while the site's baseline reads the ledger's history. We built
  `persistence-ladder` for this backtest, and no analyst run has used it.
- The draft skill excludes a series that moves by a near-constant step, but no
  rule defines one, and W824RC1 alone moves that way here. The ablation scores
  every matched target, so the agent's reading of that exclusion is part of the
  treatment.

## Ablation plan

To test the pack on agents:

1. Install the `stan` extra in the analyst's environment and confirm that a fit
   runs in its Linux sandbox. stanli 0.25.0 publishes wheels only. Its Linux
   wheels need glibc 2.28 or newer on x86_64 or aarch64, and none covers musl.
   CI installs every extra, so a runner without a matching wheel would fail the
   whole sync.
2. Give the analyst the draft skill below. It adds `stanli-ar1-t` to the
   default candidates and, in ladder mode, has the agent submit its 19
   quantiles.
3. Run matched analyst runs on the same targets, resolver and model, with and
   without the skill, in fast and ladder prompt modes. Choose the targets
   without reference to the skill's exclusions or its warning fallback. The
   agent applies the exclusions and the fallback itself, and the analysis scores
   every matched target, so both count as part of the treatment. Report the
   targets where the agent used the candidate as a secondary subgroup analysis.
4. Score resolved runs through the Brier reward export and apply the gate in
   `docs/pack-promotion.md`, which measures accuracy by normalized CRPS first
   and interval coverage second.

We sized the ablation from the backtest, using the ladder model's log CRPS as a
proxy for the paired agent difference. Against `persistence-ladder`, the log
CRPS ratio of `stanli-ar1-t-ladder` has a target-level standard deviation of
0.40 with 60 prints and 0.53 with 36. Targets in one series correlate, with
intraclass correlations of 0.17 and 0.16 from a one-way ANOVA. On that proxy, we
estimate 532 matched targets, or 25 independent series, for 80% power to detect
a 10% reduction in geometric-mean CRPS with 60 prints. With 36 prints, the
estimates are 880 targets or 39 series. The target count allows for clustering
within series, and the series count treats each series mean as one observation.
Both assume about 23 targets per series, as in the backtest. A 5%
reduction takes about 2,250 targets or 104 series with 60 prints, and 3,710
targets or 163 series with 36, more than the 46 series here. The paired agent
study will need its own power calculation for mean normalized CRPS, the gate's
primary metric. Across all 1,047 model-backtest targets, the fixed ladder cuts
geometric-mean CRPS by 8.5% with 60 prints and 9.6% with 36 against
`persistence-ladder`. The paired agent study will estimate the effect of giving
agents this candidate.

### Draft pack skill

We also tested a rule that picks among the three programs by walk-forward MAE
and skips any that warns. On the gate's primary metric, normalized CRPS, the
rule's ladder beats `persistence-ladder` in both windows while
`stanli-ar1-t-ladder`'s intervals reach zero, but W824RC1 supplies that edge. On
the other 45 series, the rule's ladder scores 1.000 and 1.008 times
`stanli-ar1-t-ladder`'s in the two windows. On W729RC1 (Medicaid), the rule used
`stanli-ar1-diff-t` on all 24 targets in both windows and scored 1.218 and 1.212
of persistence's CRPS, against 0.992 and 1.015 for `stanli-ar1-t`. On mean normalized CRPS, the rule's ladder minus
`stanli-ar1-t-ladder`'s is -0.018 (-0.073, +0.020) with 60 prints and -0.012
(-0.079, +0.031) with 36, and without W824RC1 it is +0.006 (-0.009, +0.026) and
+0.017 (-0.0001, +0.037), whose lower end sits at zero. The rule's edge comes
from one series, so the draft runs `stanli-ar1-t` alone.

We will test a fixed `stanli-ar1-t` candidate with a warning fallback. On warned
targets, its ladder's geometric-mean CRPS ratios against `persistence-ladder`
were 1.063 with 60 prints and 1.042 with 36. Its mean normalized CRPS minus
`persistence-ladder`'s was +0.048 with 60 prints and -0.006 with 36. Using
`persistence-ladder` on the warned targets moves the full sample's mean
normalized CRPS by -0.001 (-0.003, +0.0003) with 60 prints and +0.000 (-0.003,
+0.004) with 36. The backtest neither supports nor rules out the fallback. We
keep it because a sampler warning means the draws may not represent the
posterior. With 60 prints, `stanli-ar1-t-ladder` also varies less from target to
target than the rule's, so on the same proxy a 10% test needs about 25 series
against the rule's 56. With 36 prints, the two need about 39 and 40.

> For a repeated numeric series with at least 36 prints, also run
> `stanli-ar1-t` on its last 60 prints. If its diagnostics end in a WARNING,
> forecast as you would without this skill. Otherwise treat it as a baseline
> candidate, and in ladder mode submit its 19 posterior quantiles as the
> threshold ladder. Record the candidate JSON in the trace. Move off the
> candidate only with named current evidence, as for any baseline.
>
> Do not use this for a series with fewer than 36 prints, a target more than one
> step past the last print, a series with a known recent break, or a series that
> moves by a near-constant step each print. Expect its 80% intervals on levels
> to run narrow.

## Limitations

- The programs forecast one step ahead and ignore seasonality, release
  calendars and other series.
- The programs ignore the correlation that shared rounding errors induce across
  neighboring residuals.
- A sampler warning flags a candidate but doesn't drop it. The draft skill falls
  back when one appears.
- No run covers a history longer than 60 prints or shorter than 36.
- The backtest scores each target against the earliest sampled ALFRED vintage
  that contains it. Vintages are sampled twice a month, so that sample can
  already include a revision to the first release.
- We have fit the programs under a macOS deny-write sandbox and on CI's Ubuntu
  runner, but not in the analyst's Linux sandbox.
