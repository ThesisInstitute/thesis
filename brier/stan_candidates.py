"""Bayesian model candidates fit with stanli.

stanli (https://github.com/seantalts/stanli) ships the Stan compiler,
stan-math and a NUTS sampler in one shared library, so it needs no C++
toolchain and no per-model compile. Where the library embeds stanc3, as the
macOS wheel does, a program compiles in-process and stanli writes no files;
otherwise it runs a bundled stanc in a temporary directory. Nobody has fit it
in the analyst's Linux sandbox. It is an optional dependency (the ``stan``
extra) and is imported inside the builder.

Every program receives the same data: ``N``, the raw history ``y``, its
standardized form ``y_std = (y - y_loc) / y_scale``, ``y_loc`` (the last print),
``y_scale`` (a robust scale of the one-step changes, see ``standardization``) and
``y_grid``, the increment the prints are reported on. A program must expose a
finite scalar ``y_next``, in raw units, and should define it in generated
quantities as one draw from the next print's posterior predictive distribution.
It must be one file, so a candidate's JSON carries the whole program.

Agencies round official prints, so a series often repeats one, and repeated
prints can make a Student-t likelihood favor scales near zero. The built-in
programs treat each print as the latent value plus rounding error uniform on
half a grid step either way (variance ``y_grid**2 / 12``). They approximate that
noise by adding its contribution, for every print a residual involves, to the
squared Student-t scale, and ignore the correlation that shared rounding errors
induce across neighboring residuals.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from decimal import Decimal
from fractions import Fraction
from statistics import median
from typing import Any, Sequence

from brier.timeseries import (
    DEFAULT_GENERATED_AT,
    BacktestScore,
    ForecastInterval,
    ForecastModelCandidate,
    TimeSeriesObservation,
    candidate_id,
    ensure_strictly_brackets_point,
    normalize_history,
    package_version,
    quantile,
    round_values,
    utc_now,
    widen_equal_interval,
)

CHAINS = 4
WARMUP = 1000
SAMPLES_PER_CHAIN = 1000
QUANTILE_LEVELS: tuple[float, ...] = tuple(
    round(0.05 * index, 2) for index in range(1, 20)
)
BACKTEST_MAX_ROWS = 24
MAX_RHAT = 1.01
CUSTOM_MODEL = "stanli-custom"
SAMPLER_WARNING = (
    "WARNING: sampler diagnostics failed; treat this candidate as unreliable"
)
# A float holds any number of up to 15 significant digits, so within this many
# grid steps of zero each print names one step.
MAX_GRID_STEPS = 1e15
PLAIN_KEY = re.compile(r"[A-Za-z0-9_]+")
TIE_WARNING = (
    "WARNING: posterior predictive quantiles tie, so they do not form a valid ladder"
)

_DATA_BLOCK = """data {
  int<lower=3> N;
  vector[N] y_std;
  real y_loc;
  real<lower=0> y_scale;
  real<lower=0> y_grid;
}"""

STAN_PROGRAMS: dict[str, str] = {
    # Random walk with drift and Student-t steps: the Bayesian counterpart of
    # the statsmodels local-level candidate, with heavy tails for release
    # shocks and parameter uncertainty in the predictive draws.
    "stanli-rw-drift-t": _DATA_BLOCK
    + """
transformed data {
  vector[N - 1] d = y_std[2:N] - y_std[1:(N - 1)];
  // Rounding variance of one print, in standardized units.
  real round_var = square(y_grid / y_scale) / 12;
}
parameters {
  real delta;
  real<lower=0> sigma;
  real<lower=1> nu;
}
transformed parameters {
  // A one-step change carries the rounding errors of two prints.
  real<lower=0> tau = sqrt(square(sigma) + 2 * round_var);
}
model {
  delta ~ normal(0, 1);
  sigma ~ normal(0, 2);
  nu ~ gamma(2, 0.1);
  d ~ student_t(nu, delta, tau);
}
generated quantities {
  real y_next = y_loc + y_scale * (y_std[N] + student_t_rng(nu, delta, tau));
}
""",
    # AR(1) around a fitted mean with Student-t errors, for rates and monthly
    # changes that revert rather than wander. phi stays inside (-1, 1), but as
    # it nears 1 the mean drops out and the program approaches a random walk
    # without drift, so trending levels suit stanli-rw-drift-t or
    # stanli-ar1-diff-t better.
    "stanli-ar1-t": _DATA_BLOCK
    + """
transformed data {
  real y_bar = mean(y_std);
  real y_spread = sd(y_std) + 1;
  real round_var = square(y_grid / y_scale) / 12;
}
parameters {
  real m;
  real<lower=-1, upper=1> phi;
  real<lower=0> sigma;
  real<lower=1> nu;
}
transformed parameters {
  // The residual carries this print's rounding error and phi times the last.
  real<lower=0> tau = sqrt(square(sigma) + (1 + square(phi)) * round_var);
}
model {
  m ~ normal(y_bar, 2 * y_spread);
  sigma ~ normal(0, 2 * y_spread);
  nu ~ gamma(2, 0.1);
  y_std[2:N] ~ student_t(nu, m + phi * (y_std[1:(N - 1)] - m), tau);
}
generated quantities {
  real y_next = y_loc
                + y_scale * student_t_rng(nu, m + phi * (y_std[N] - m), tau);
}
""",
    # AR(1) on the one-step changes with drift and Student-t errors
    # (ARIMA(1,1,0)), for levels whose changes carry momentum.
    "stanli-ar1-diff-t": _DATA_BLOCK
    + """
transformed data {
  vector[N - 1] d = y_std[2:N] - y_std[1:(N - 1)];
  real round_var = square(y_grid / y_scale) / 12;
}
parameters {
  real delta;
  real<lower=-1, upper=1> phi;
  real<lower=0> sigma;
  real<lower=1> nu;
}
transformed parameters {
  // The residual carries r[t] - (1 + phi) r[t-1] + phi r[t-2] of rounding
  // errors r.
  real<lower=0> tau
      = sqrt(square(sigma) + (1 + square(1 + phi) + square(phi)) * round_var);
}
model {
  delta ~ normal(0, 1);
  sigma ~ normal(0, 2);
  nu ~ gamma(2, 0.1);
  d[2:(N - 1)] ~ student_t(nu, delta + phi * (d[1:(N - 2)] - delta), tau);
}
generated quantities {
  real y_next = y_loc
                + y_scale * (y_std[N]
                             + student_t_rng(nu, delta + phi * (d[N - 1] - delta),
                                             tau));
}
""",
}

MIN_OBSERVATIONS: dict[str, int] = {
    "stanli-rw-drift-t": 3,
    "stanli-ar1-t": 3,
    "stanli-ar1-diff-t": 4,
    CUSTOM_MODEL: 3,
}


def standardization(values: Sequence[float], grid: float) -> tuple[float, float]:
    """Return ``(y_loc, y_scale)``: the last print and a robust step scale.

    The scale is ``1.4826`` times the median absolute deviation (MAD) of the
    one-step changes. When more than half the changes are equal the MAD is 0, so
    ``sqrt(pi / 2)`` times the mean absolute deviation replaces it. When all of
    them are equal, the scale is the size of that change, or the grid for a flat
    history.

    Prints are whole multiples of the grid, so the changes are whole numbers of
    grid steps and fractions give their deviations without float error.
    Subtracting the prints as floats gives the same value to about nine digits on
    ordinary series, and that result is returned. Where float error or a print
    off the grid makes the two disagree, the one from whole steps is.
    """

    if not (math.isfinite(grid) and grid > 0):
        raise ValueError("grid must be a finite positive increment")
    if not max(abs(value) for value in values) <= MAX_GRID_STEPS * grid:
        raise ValueError(
            f"a print is more than {MAX_GRID_STEPS:.0e} steps of the grid {grid:g} "
            "from zero; pass a coarser grid"
        )
    prints = [round(value / grid) for value in values]
    steps = [Fraction(after - before) for before, after in zip(prints, prints[1:])]
    changes = [after - before for before, after in zip(values, values[1:])]

    def spread(amounts: Sequence[Any]) -> Any:
        """The scale of the changes, in the unit ``amounts`` states them in."""

        if median_absolute_deviation(steps) > 0:
            return 1.4826 * median_absolute_deviation(amounts)
        if len(set(steps)) > 1:
            average = sum(amounts) / len(amounts)
            deviations = [abs(amount - average) for amount in amounts]
            return math.sqrt(math.pi / 2) * (sum(deviations) / len(deviations))
        return abs(amounts[0])

    if not any(steps):
        return float(values[-1]), grid
    exact = grid * spread(steps)
    scale = spread(changes)
    return float(values[-1]), scale if math.isclose(scale, exact) else exact


def median_absolute_deviation(values: Sequence[Any]) -> Any:
    center = median(values)
    return median(abs(value - center) for value in values)


def stan_data(values: Sequence[float], grid: float) -> dict[str, Any]:
    """The data every program receives."""

    loc, scale = standardization(values, grid)
    if scale == 0:
        raise ValueError("the scale is too small for a float")
    y_std = [(value - loc) / scale for value in values]
    if not all(math.isfinite(value) for value in (scale, *y_std)):
        raise ValueError("the standardized history overflows a float")
    return {
        "N": len(values),
        "y": list(values),
        "y_std": y_std,
        "y_loc": loc,
        "y_scale": scale,
        "y_grid": grid,
    }


def observation_grid(values: Sequence[float]) -> float:
    """Infer the increment the prints are reported on.

    The grid is ``10**-d`` for the most decimal places any print shows, trailing
    zeros dropped, once every print is rounded to 12 significant digits at the
    scale of the largest. That rounding drops float noise such as the last
    digits of ``0.1 + 0.2``. Whole-number prints give 1.
    """

    finite = [float(value) for value in values if math.isfinite(value)]
    largest = max((abs(value) for value in finite), default=0.0)
    if largest == 0:
        return 1.0
    keep = 11 - math.floor(math.log10(largest))
    places = 0
    for value in finite:
        exponent = Decimal(repr(round(value, keep))).normalize().as_tuple().exponent
        if isinstance(exponent, int):
            places = max(places, -exponent)
    return 10.0**-places


def stanli_seed(identifier: str) -> int:
    """Derive a stable sampler seed from a candidate id."""

    digest = hashlib.sha256(identifier.encode()).hexdigest()
    return int(digest[:8], 16) % (2**31 - 1) + 1


def model_key(model: str, source: str) -> str:
    """The model name a candidate id hashes; a custom program adds its hash."""

    return model if model != CUSTOM_MODEL else f"{model}.{program_sha256(source)}"


def stanli_history(
    history: Sequence[TimeSeriesObservation | dict[str, Any]],
) -> tuple[TimeSeriesObservation, ...]:
    """Validate a history and write each period as a string and each value as a
    float.

    Replay reads a record's history back from JSON, where a period is a string
    and a value a float, so the builder records exactly that. An observation
    passed from Python with an integer value would otherwise record ``4`` where
    replay rebuilds ``4.0``.
    """

    return tuple(
        TimeSeriesObservation(period=str(point.period), value=float(point.value))
        for point in normalize_history(history)
    )


def build_stanli_candidate(
    *,
    model: str,
    target_data_point_id: str,
    target_period: str,
    history: Sequence[TimeSeriesObservation | dict[str, Any]],
    generated_at: str | None = None,
    round_increment: float | None = None,
    program: str | None = None,
    grid: float | None = None,
    backtest: bool = True,
) -> ForecastModelCandidate:
    """Fit a stanli program and summarize its posterior predictive draws.

    ``model`` names a built-in program, or ``stanli-custom`` with ``program``
    holding Stan source that follows the module's data contract. ``grid`` is
    the increment the history is reported on; by default it is inferred from
    the prints' decimal places.
    """

    source = resolve_program(model, program)
    normalized_history = stanli_history(history)
    minimum = MIN_OBSERVATIONS[model]
    if len(normalized_history) < minimum:
        raise ValueError(f"{model} needs at least {minimum} observations")

    identifier = candidate_id(
        target_data_point_id,
        target_period,
        "stanli",
        model_key(model, source),
        normalized_history,
    )
    seed = stanli_seed(identifier)
    values = [observation.value for observation in normalized_history]
    grid_inferred = grid is None
    # Replay copies these from a record. Recording them as one type each means a
    # record that holds another type, such as true for 1.0, can't match.
    grid = observation_grid(values) if grid is None else float(grid)
    if round_increment is not None:
        round_increment = float(round_increment)
    data = stan_data(values, grid)
    draws, sampler = sample_next(source, data, seed)

    quantiles = {level: quantile(draws, level) for level in QUANTILE_LEVELS}
    point, p10, p90, p05, p95 = rounded_summary(quantiles, round_increment)

    latest = normalized_history[-1]
    return ForecastModelCandidate(
        candidate_id=identifier,
        target_data_point_id=target_data_point_id,
        target_period=target_period,
        generated_at=str(generated_at or utc_now()),
        train_cutoff=latest.period,
        library="stanli",
        library_version=package_version("stanli"),
        model_name=model,
        point_estimate=point,
        p10=p10,
        p50=point,
        p90=p90,
        interval80=ForecastInterval(lower=p10, upper=p90, level=0.8),
        interval90=ForecastInterval(lower=p05, upper=p95, level=0.9),
        interval_method="posterior_predictive",
        calibration_n=len(normalized_history),
        history=tuple(normalized_history),
        backtest_score=(
            backtest_stanli(
                model,
                normalized_history,
                program=source,
                grid=grid,
                target_data_point_id=f"{target_data_point_id}:{target_period}",
            )
            if backtest
            else None
        ),
        diagnostics=tuple(
            diagnostic_lines(model, seed, len(draws), sampler, quantiles)
        ),
        posterior_predictive={
            "draws": len(draws),
            "chains": CHAINS,
            "warmup": WARMUP,
            "samplesPerChain": SAMPLES_PER_CHAIN,
            "seed": seed,
            "quantiles": quantile_rows(quantiles),
            "standardization": {
                "yLoc": data["y_loc"],
                "yScale": data["y_scale"],
                "yGrid": grid,
                "gridInferred": grid_inferred,
            },
            "roundIncrement": round_increment,
            "sampler": sampler,
            "program": {
                "name": model,
                "sha256": program_sha256(source),
                "source": source,
            },
        },
    )


def rounded_summary(
    quantiles: dict[float, float],
    round_increment: float | None,
) -> tuple[float, float, float, float, float]:
    """Round the predictive quantiles a candidate publishes.

    Returns ``(point, p10, p90, p05, p95)`` from the median and the 10th, 90th,
    5th and 95th percentiles, with ``p05 <= p10 < point < p90 <= p95``. Where a
    step of the rounding increment can't move an endpoint off the point, the
    endpoint moves to the next float.
    """

    point, p10, p90, p05, p95 = round_values(
        [
            quantiles[0.5],
            quantiles[0.1],
            quantiles[0.9],
            quantiles[0.05],
            quantiles[0.95],
        ],
        round_increment,
    )
    if p10 == p90:
        p10, p90 = widen_equal_interval(point, round_increment)
    p10, p90 = ensure_strictly_brackets_point(point, p10, p90, round_increment)
    p05, p95 = ensure_strictly_brackets_point(point, p05, p95, round_increment)
    p10, p90 = next_float_outside(point, p10, p90)
    p05, p95 = next_float_outside(point, p05, p95)
    return point, p10, p90, min(p05, p10), max(p95, p90)


def next_float_outside(point: float, lower: float, upper: float) -> tuple[float, float]:
    """Move an endpoint that still touches the point to the next float out."""

    if not lower < point:
        lower = math.nextafter(point, -math.inf)
    if not upper > point:
        upper = math.nextafter(point, math.inf)
    if not (math.isfinite(lower) and math.isfinite(upper)):
        raise ValueError("an interval endpoint is not finite")
    return lower, upper


def quantile_rows(quantiles: dict[float, float]) -> list[dict[str, float]]:
    return [
        {"probability": level, "value": quantiles[level]} for level in QUANTILE_LEVELS
    ]


def sampler_failed(sampler: dict[str, Any]) -> bool:
    """Whether a fit's diagnostics fail: a divergence, or an R-hat too high
    or not finite on a parameter that varies across draws."""

    return (
        sampler["divergences"] > 0
        or sampler["nonFiniteRhat"] > 0
        or (sampler["maxRhat"] is not None and sampler["maxRhat"] > MAX_RHAT)
    )


def diagnostic_lines(
    model: str,
    seed: int,
    draw_count: int,
    sampler: dict[str, Any],
    quantiles: dict[float, float],
) -> list[str]:
    if sampler["maxRhat"] is None and not sampler["nonFiniteRhat"]:
        convergence = "no parameter varies across draws"
    else:
        convergence = "max R-hat " + (
            "n/a" if sampler["maxRhat"] is None else f"{sampler['maxRhat']:.3f}"
        )
        if sampler["nonFiniteRhat"]:
            convergence += (
                f" (not finite on {sampler['nonFiniteRhat']} varying parameters)"
            )
        convergence += "; min bulk ESS " + (
            "n/a" if sampler["minEssBulk"] is None else f"{sampler['minEssBulk']:.0f}"
        )
    lines = [
        f"stanli {model}: NUTS, {CHAINS} chains x {SAMPLES_PER_CHAIN} draws "
        f"after {WARMUP} warmup, seed {seed}",
        f"posterior predictive quantiles from {draw_count} draws of y_next",
        f"sampler: {sampler['divergences']} divergent transitions; {convergence}",
    ]
    if sampler_failed(sampler):
        lines.append(SAMPLER_WARNING)
    values = [quantiles[level] for level in QUANTILE_LEVELS]
    if any(upper <= lower for lower, upper in zip(values, values[1:])):
        lines.append(TIE_WARNING)
    return lines


def reject_includes(source: str) -> None:
    """Refuse a program that could pull in another file, which its JSON can't carry.

    stanc reads ``#include`` wherever a token can start, not only at the start
    of a line, and stanli hands the compiler include paths only when the source
    contains that text. Refusing the text anywhere, comments included, leaves no
    way to reach another file.
    """

    if "#include" in source:
        raise ValueError(
            "Stan programs must be one file: the runner rejects any #include, "
            "even in a comment, so the candidate JSON carries the whole program"
        )


def resolve_program(model: str, program: str | None) -> str:
    if model == CUSTOM_MODEL:
        if not program or not program.strip():
            raise ValueError(f"{CUSTOM_MODEL} needs a Stan program")
        reject_includes(program)
        return program
    if program is not None:
        raise ValueError(f"{model} is a built-in program; pass {CUSTOM_MODEL} instead")
    if model not in STAN_PROGRAMS:
        raise ValueError(f"Unsupported stanli model {model!r}")
    return STAN_PROGRAMS[model]


def program_sha256(source: str) -> str:
    return hashlib.sha256(source.encode()).hexdigest()


def sample_next(
    source: str, data: dict[str, Any], seed: int
) -> tuple[list[float], dict[str, Any]]:
    """Sample ``y_next`` and return its draws with sampler diagnostics.

    R-hat and bulk ESS cover the parameters that vary across draws, other
    than ``y_next`` and the sampler's own columns. stanli reports NaN for a
    constant column, such as a transformed parameter fixed by the data, so
    those columns drop out; a non-finite R-hat on a varying parameter counts
    as a failure.
    """

    try:
        import stanli
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "stanli is not installed; install the brier stan extra "
            "or request a non-stanli model"
        ) from exc

    try:
        stan_model = stanli.Model(stan_code=source, data=data, seed=seed)
    except RuntimeError as exc:
        # stanli raises RuntimeError for a parse or type error and for data that
        # does not match the data block.
        raise ValueError(f"Stan program failed to compile or bind data: {exc}") from exc
    if any(name.split("[", 1)[0] == "y_next" for name in stan_model.constrained_names):
        # The R-hat check below skips y_next, so as a parameter nothing would
        # check its chains.
        raise ValueError(
            "y_next is declared in parameters, where the R-hat check skips it; "
            "define it in generated quantities"
        )
    fit = stan_model.sample(
        chains=CHAINS,
        seed=seed,
        warmup=WARMUP,
        samples=SAMPLES_PER_CHAIN,
        refresh=0,
    )
    if "y_next" not in fit.variables:
        raise ValueError("Stan program must define the generated quantity y_next")
    if tuple(fit.variables["y_next"]) != ():
        raise ValueError("y_next must be a scalar, one draw of the next print")
    draws = [float(value) for value in fit["y_next"]]
    if not draws or not all(math.isfinite(value) for value in draws):
        raise ValueError("y_next draws must all be finite")

    summary = fit.summary()
    # (chains, draws, columns), in the summary's column order. A column
    # holding a NaN counts as varying, so its NaN R-hat fails the fit.
    columns = fit.draws()
    varying = [
        index
        for index, name in enumerate(summary.names)
        if name != "y_next"
        and not name.endswith("__")
        and not columns[:, :, index].min() == columns[:, :, index].max()
    ]
    r_hats = [float(summary.r_hat[index]) for index in varying]
    ess_bulk = [float(summary.ess_bulk[index]) for index in varying]
    sampler = {
        "divergences": int(sum(int(count) for count in fit.divergences)),
        "maxRhat": max(
            (value for value in r_hats if math.isfinite(value)), default=None
        ),
        "minEssBulk": min(
            (value for value in ess_bulk if math.isfinite(value)), default=None
        ),
        "nonFiniteRhat": sum(1 for value in r_hats if not math.isfinite(value)),
    }
    return draws, sampler


def replay_stanli_candidate(record: dict[str, Any]) -> dict[str, Any]:
    """Rebuild a stanli candidate from the inputs its own JSON records.

    The inputs are the target, history, model, rounding increment, creation time,
    any custom program, whether the grid was inferred, the grid if it wasn't, and
    whether the record has a walk-forward score. The builder derives everything
    else, the id, seed, ``yLoc``, ``yScale``, sampler settings and built-in program
    included, so an edit to one of those shows up in :func:`replay_mismatches`.
    """

    block = record["posteriorPredictive"]
    scaling = block["standardization"]
    model = record["modelName"]
    rebuilt = build_stanli_candidate(
        model=model,
        target_data_point_id=record["targetDataPointId"],
        target_period=record["targetPeriod"],
        history=record["history"],
        generated_at=record["generatedAt"],
        round_increment=block["roundIncrement"],
        program=block["program"]["source"] if model == CUSTOM_MODEL else None,
        grid=None if scaling["gridInferred"] else scaling["yGrid"],
        # A build with backtest=False records no score, so only a recorded
        # score is recomputed.
        backtest=record["backtestScore"] is not None,
    )
    return json.loads(json.dumps(rebuilt.as_dict()))


def replay_mismatches(record: dict[str, Any]) -> list[str]:
    """Replay a stanli record and name each field that differs from the rebuild.

    Fields compare as JSON text, so a string, a boolean or an integer where the
    builder writes a float differs, and so does a field only one side has. An
    entry of the posterior predictive block is named
    ``posteriorPredictive.<entry>``. A key that isn't plain ASCII letters, digits
    and underscores is JSON-quoted, so it can't read as another field or as two.
    """

    block = "posteriorPredictive"
    rebuilt = replay_stanli_candidate(record)

    def differing(recorded: dict[str, Any], replayed: dict[str, Any]) -> list[str]:
        return [
            key if PLAIN_KEY.fullmatch(key) else json.dumps(key)
            for key in {**replayed, **recorded}
            if key not in recorded
            or key not in replayed
            or json.dumps(recorded[key], sort_keys=True)
            != json.dumps(replayed[key], sort_keys=True)
        ]

    names = [name for name in differing(record, rebuilt) if name != block]
    nested = differing(record[block], rebuilt[block])
    return names + [f"{block}.{name}" for name in nested]


def backtest_stanli(
    model: str,
    history: Sequence[TimeSeriesObservation],
    *,
    program: str | None = None,
    grid: float | None = None,
    max_rows: int = BACKTEST_MAX_ROWS,
    target_data_point_id: str = "_backtest",
) -> BacktestScore | None:
    """Walk forward one step over the most recent ``max_rows`` cutoffs.

    Every cutoff fits with the full history's grid when ``grid`` is None.
    Each cutoff's seed comes from ``target_data_point_id`` and the cutoff, so
    two targets with the same history length draw different seeds.
    """

    if grid is None:
        grid = observation_grid([observation.value for observation in history])

    minimum = MIN_OBSERVATIONS[model]
    first_cutoff = max(minimum, len(history) - max_rows)
    if first_cutoff >= len(history):
        return None

    errors: list[float] = []
    interval_hits: list[bool] = []
    interval_widths: list[float] = []
    for cutoff in range(first_cutoff, len(history)):
        actual = history[cutoff].value
        candidate = build_stanli_candidate(
            model=model,
            target_data_point_id=f"{target_data_point_id}:walk-forward",
            target_period=history[cutoff].period,
            history=history[:cutoff],
            generated_at=DEFAULT_GENERATED_AT,
            program=program if model == CUSTOM_MODEL else None,
            grid=grid,
            backtest=False,
        )
        errors.append(abs(actual - candidate.point_estimate))
        interval_hits.append(
            candidate.interval80.lower <= actual <= candidate.interval80.upper
        )
        interval_widths.append(candidate.interval80.upper - candidate.interval80.lower)

    return BacktestScore(
        method="walk_forward_1_step",
        rows=len(errors),
        mean_absolute_error=sum(errors) / len(errors),
        interval80_coverage=sum(interval_hits) / len(interval_hits),
        mean_interval80_width=sum(interval_widths) / len(interval_widths),
    )
