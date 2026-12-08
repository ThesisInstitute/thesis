"""Bayesian model candidates fit with stanli.

stanli (https://github.com/seantalts/stanli) ships the Stan compiler,
stan-math and a NUTS sampler in one shared library, so it needs no C++
toolchain and no per-model compile. Where the library embeds stanc3, as the
macOS wheel does, a program compiles in-process and stanli writes no files;
otherwise it runs a bundled stanc in a temporary directory. Nobody has fit it
in the analyst's Linux sandbox. It is an optional dependency (the ``stan``
extra) and is imported inside the builder.

Every program receives the same data: ``N``, the raw history ``y``, its
standardized form ``y_std = (y - y_loc) / y_scale``, ``y_loc``, ``y_scale`` and
``y_grid``. ``y_loc`` is the last print, ``y_scale`` a robust scale of the
one-step changes or one of its fallbacks (see ``standardization``), and
``y_grid`` the increment the prints are reported on, inferred from their
decimal places unless the caller gives one (0 turns the built-in programs'
rounding term off and drops the grid from the scale's threshold and fallback;
an inferred grid is 0 once the prints need 324 decimal places, as
``[0.0, 5e-324, 1e-323]`` do). A program must expose a finite scalar output
named ``y_next``, in raw units, and should define it in generated quantities as
one draw from the next print's posterior predictive distribution. The builder
checks the output's name, shape and finite draws, and refuses a ``y_next``
declared in parameters, which the R-hat check would skip. A program must be one
file: the builder and replay refuse any ``#include``, even in a comment, so a
candidate's JSON carries the whole program. The built-in programs fit ``y_std``
under fixed priors. Multiplying the history and grid by a power of two
multiplies a history- or grid-derived ``y_scale`` by the same factor when both
calculations stay in the normal floating-point range, including intermediate
arithmetic. For the histories sampled in the tests, rescaling the history and
an explicit grid by a power of two with the same seed rescaled every unrounded
predictive quantile exactly. With the grid held fixed, an exact translation
preserves ``y_scale`` when ``1e-12 * max_abs_print <= 1e-6 * grid`` holds in
floating-point arithmetic before and after the shift. Otherwise the scale's
noise threshold grows with the largest absolute print, so a shift can change
which rule sets the scale, and with it the forecast's width. When the shifted
prints aren't exact in floating point, the shift changes their float error,
which can carry a deviation near the threshold across it, and the sampler can
amplify even a tiny change into differences of Monte Carlo size.

Official prints are rounded, and rounded series repeat a print often.
Repeated prints can make a Student-t likelihood favor scales near zero and
produce a nearly degenerate forecast. The built-in programs treat each print
as the latent value plus rounding error uniform on half a grid step either way
(variance ``y_grid**2 / 12``), and approximate that noise by adding its
contribution, for every print a residual involves, to the squared Student-t
scale. A positive ``y_grid`` keeps that scale bounded away from zero. The
programs ignore the correlation that shared rounding errors induce across
neighboring residuals.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from decimal import Decimal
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


def stanli_model_names() -> tuple[str, ...]:
    return (*STAN_PROGRAMS, CUSTOM_MODEL)


def standardization(values: Sequence[float], grid: float = 0.0) -> tuple[float, float]:
    """Return ``(y_loc, y_scale)``: the last print and a robust step scale.

    The scale comes from the median absolute deviation (MAD) of the one-step
    changes. Rounded series often repeat a print or a change, which can zero
    the MAD, so the mean absolute deviation backs it up.

    Both count only past a noise threshold,
    ``max(1e-6 * grid, 1e-12 * max_abs_print)`` in floating-point arithmetic.
    Float error makes equal decimal changes differ slightly (``4.1 - 4.0`` and
    ``104.1 - 104.0`` are both one step of 0.1 but differ in the 14th digit),
    and that error grows with the level. The threshold is meant to keep that
    error from making either deviation count when its exact value is 0. When
    the threshold rounds to 0 or to the smallest positive float, which happens
    when no print exceeds about 7.4e-312 in absolute value and the grid, given
    or inferred, is below about 7.4e-318, float error can make even such a
    deviation count. At larger scales too, float error can push a deviation
    just under the threshold over it: the exact MAD of
    ``[100000.123456, 100000.1234562, 100000.1234562]`` is 1e-7, under its
    threshold of about 1.000001e-7, but its float MAD is above it. Use
    ``1.4826 * MAD`` when
    that product exceeds ``1.4826 * threshold`` in floating-point arithmetic.
    Otherwise, use ``sqrt(pi/2) * mean absolute deviation`` when the unscaled
    mean absolute deviation exceeds the threshold. If neither check passes,
    use the absolute first change, then a positive grid, then 1. The absolute
    first change has no threshold, so a computed history such as
    ``[0.3, 0.1 + 0.2, 0.1 + 0.2]`` takes its float error, about 5.6e-17, as
    the scale. A history of finite floats raises ``ValueError`` when one of
    its changes overflows a float or when float overflow makes its scale
    infinite.
    Multiplying
    the history and grid by a power of two multiplies a history- or
    grid-derived scale by the same factor when both calculations stay in the
    normal floating-point range, including intermediate arithmetic.

    With the grid held fixed, an exact translation preserves the scale when
    ``1e-12 * max_abs_print <= 1e-6 * grid`` holds in floating-point arithmetic
    before and after the shift. Otherwise the threshold grows with the largest
    print, so a shift can change which rule sets the scale even when every
    print and change stays exact. The threshold applies to the two deviations,
    not to each change: with grid 0.1, ``[0, 0, 1]`` has scale 0.7413, and
    shifted by 1e12 its deviations fall under the threshold and the scale falls
    to the grid.
    ``[0, 0, 1, 2, 4]`` falls to the grid when shifted by 2**39, although each
    of its nonzero deviations, 1, stays above that threshold of 0.55.
    """

    loc = float(values[-1])
    diffs = [values[index] - values[index - 1] for index in range(1, len(values))]
    if not all(math.isfinite(diff) for diff in diffs):
        raise ValueError("the history's changes or their scale overflow a float")
    scale = 0.0
    if diffs:
        noise = max(grid * 1e-6, 1e-12 * max(abs(float(value)) for value in values))
        center = median(diffs)
        scale = 1.4826 * median(abs(diff - center) for diff in diffs)
        if not scale > 1.4826 * noise:
            average = sum(diffs) / len(diffs)
            spread = sum(abs(diff - average) for diff in diffs) / len(diffs)
            scale = math.sqrt(math.pi / 2) * spread if spread > noise else 0.0
        if not scale > 0:
            scale = abs(diffs[0])
    if not math.isfinite(scale):
        raise ValueError("the history's changes or their scale overflow a float")
    if not scale > 0:
        scale = grid if grid > 0 else 1.0
    return loc, scale


def observation_grid(values: Sequence[float]) -> float:
    """Infer the increment the prints are reported on.

    The grid is ``10**-d`` for the most decimal places any print shows, trailing
    zeros dropped, once every print is rounded to 12 significant digits at the
    scale of the largest. Whole-number prints give 1, and float noise such as
    ``0.1 + 0.2`` or ``0.3 - (0.1 + 0.2)`` does not shrink the grid.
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
    legacy_endpoints: bool = False,
) -> ForecastModelCandidate:
    """Fit a stanli program and summarize its posterior predictive draws.

    ``model`` names a built-in program, or ``stanli-custom`` with ``program``
    holding Stan source that follows the module's data contract. ``grid`` is
    the increment the history is reported on; by default it is inferred from
    the prints' decimal places. ``legacy_endpoints`` is for replay only: see
    :func:`rounded_summary`. It applies to the walk-forward fits as well.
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
    if grid is None:
        grid = observation_grid(values)
    elif not (math.isfinite(grid) and grid >= 0):
        raise ValueError("grid must be a finite non-negative increment")
    loc, scale = standardization(values, grid)
    draws, sampler = sample_next(
        source, normalized_history, loc=loc, scale=scale, grid=grid, seed=seed
    )

    quantiles = {level: empirical_quantile(draws, level) for level in QUANTILE_LEVELS}
    point, p10, p90, p05, p95 = rounded_summary(
        quantiles, round_increment, legacy_endpoints=legacy_endpoints
    )

    latest = normalized_history[-1]
    return ForecastModelCandidate(
        candidate_id=identifier,
        target_data_point_id=target_data_point_id,
        target_period=target_period,
        generated_at=generated_at or utc_now(),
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
                legacy_endpoints=legacy_endpoints,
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
                "yLoc": loc,
                "yScale": scale,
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
    *,
    legacy_endpoints: bool = False,
) -> tuple[float, float, float, float, float]:
    """Round the predictive quantiles a candidate publishes.

    Returns ``(point, p10, p90, p05, p95)`` from the median and the 10th, 90th,
    5th and 95th percentiles, with ``p05 <= p10 < point < p90 <= p95``. When a
    step of the rounding increment can't move an endpoint off the point, as at
    1e14 with an increment of 0.0001, the endpoint moves to the next float, and
    a non-finite endpoint raises ``ValueError``. With ``legacy_endpoints``,
    such an endpoint stays on the point and a non-finite endpoint is returned
    rather than refused, as in builds before commit 22b08c84;
    replay uses it only when asked, for candidates those builds wrote.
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
    if not legacy_endpoints:
        p10, p90 = next_float_outside(point, p10, p90)
        p05, p95 = next_float_outside(point, p05, p95)
    return point, p10, p90, min(p05, p10), max(p95, p90)


def interval_touches_point(record: dict[str, Any]) -> bool:
    """Whether a record's 80% or 90% interval has an endpoint on its point.

    This version builds one only with ``legacy_endpoints``, as builds before
    commit 22b08c84 did when a step of the rounding increment couldn't move the
    endpoint off the point.
    """

    point = record.get("pointEstimate")
    ends = [
        interval.get(side)
        for key in ("interval80", "interval90")
        if isinstance(interval := record.get(key), dict)
        for side in ("lower", "upper")
    ]
    return type(point) is float and any(
        type(end) is float and end == point for end in ends
    )


class NonFiniteEndpointError(ValueError):
    """An interval endpoint is not finite. Builds before commit 22b08c84 kept
    such an endpoint, so replay names ``--legacy-endpoints`` on this refusal."""


def next_float_outside(point: float, lower: float, upper: float) -> tuple[float, float]:
    """Move an endpoint that still touches the point to the next float out."""

    if not lower < point:
        lower = math.nextafter(point, -math.inf)
    if not upper > point:
        upper = math.nextafter(point, math.inf)
    if not (math.isfinite(lower) and math.isfinite(upper)):
        raise NonFiniteEndpointError("an interval endpoint is not finite")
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
    source: str,
    history: Sequence[TimeSeriesObservation],
    *,
    loc: float,
    scale: float,
    grid: float,
    seed: int,
) -> tuple[list[float], dict[str, Any]]:
    """Sample ``y_next`` and return its draws with sampler diagnostics.

    R-hat and bulk ESS cover the parameters that vary across draws, other
    than ``y_next`` and the sampler's own columns. stanli reports NaN for a
    constant column, such as a transformed parameter fixed by the data, so
    those columns drop out; a non-finite R-hat on a varying parameter counts
    as a failure. A history whose standardized prints overflow a float, as
    when a print's distance from the last one does, raises ``ValueError``
    before any fit.
    """

    values = [point.value for point in history]
    y_std = [(value - loc) / scale for value in values]
    if not all(math.isfinite(value) for value in y_std):
        raise ValueError("the history's standardized prints overflow a float")
    try:
        import stanli
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "stanli is not installed; install the brier stan extra "
            "or request a non-stanli model"
        ) from exc

    data = {
        "N": len(values),
        "y": values,
        "y_std": y_std,
        "y_loc": loc,
        "y_scale": scale,
        "y_grid": grid,
    }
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


def replay_stanli_candidate(
    record: dict[str, Any], *, legacy_endpoints: bool = False
) -> dict[str, Any]:
    """Rebuild a stanli candidate from its own JSON.

    The record carries everything the fit depends on: the program source, the
    history, the grid and the rounding increment. Replay first refuses, with a
    ``ValueError``, a record whose inputs no build of this version takes: a
    source that does not match its recorded hash, model name or, for a
    built-in, this version's program; a source with ``#include``; sampler
    settings other than this version's; quantile levels other than the 19; or
    a candidate id, seed, standardization or inferred grid that does not follow
    from the record. It then runs the builder on the record's inputs, with a
    walk-forward score when the record has one, and returns the candidate as
    JSON holds it, for :func:`replay_mismatches` to compare with the record.
    ``legacy_endpoints`` rebuilds with the endpoint rule of builds before
    commit 22b08c84 (see :func:`rounded_summary`), in the candidate's own fit
    and in each walk-forward fit, and changes nothing else.
    """

    block = record["posteriorPredictive"]
    source = block["program"]["source"]
    if program_sha256(source) != block["program"]["sha256"]:
        raise ValueError("recorded Stan source does not match its recorded hash")
    model = record["modelName"]
    if block["program"]["name"] != model:
        raise ValueError("recorded program name does not match the model name")
    if model in STAN_PROGRAMS:
        if source != STAN_PROGRAMS[model]:
            raise ValueError(
                f"recorded source is not this version's built-in {model} program"
            )
    elif model == CUSTOM_MODEL:
        reject_includes(source)
    else:
        raise ValueError(f"Unsupported stanli model {model!r}")
    settings = (block["chains"], block["warmup"], block["samplesPerChain"])
    if settings != (CHAINS, WARMUP, SAMPLES_PER_CHAIN):
        raise ValueError(
            "recorded sampler settings are not this version's "
            f"{CHAINS} chains, {WARMUP} warmup and {SAMPLES_PER_CHAIN} draws per chain"
        )
    levels = tuple(row["probability"] for row in block["quantiles"])
    if levels != QUANTILE_LEVELS:
        raise ValueError("recorded quantiles must list the 19 levels 0.05 to 0.95")
    history = stanli_history(record["history"])
    identifier = candidate_id(
        record["targetDataPointId"],
        record["targetPeriod"],
        "stanli",
        model_key(model, source),
        history,
    )
    if identifier != record["candidateId"]:
        raise ValueError("candidate id does not follow from the record")
    seed = stanli_seed(identifier)
    if block["seed"] != seed:
        raise ValueError("seed does not follow from the candidate id")
    values = [observation.value for observation in history]
    scaling = block["standardization"]
    grid = scaling["yGrid"]
    if not (isinstance(grid, (int, float)) and math.isfinite(grid) and grid >= 0):
        raise ValueError("grid must be a finite non-negative increment")
    if not isinstance(scaling["gridInferred"], bool):
        raise ValueError("gridInferred must be true or false")
    if scaling["gridInferred"] and grid != observation_grid(values):
        raise ValueError("inferred grid does not follow from the history")
    loc, scale = standardization(values, grid)
    if (scaling["yLoc"], scaling["yScale"]) != (loc, scale):
        raise ValueError("standardization does not follow from the history")

    rebuilt = build_stanli_candidate(
        model=model,
        target_data_point_id=record["targetDataPointId"],
        target_period=record["targetPeriod"],
        history=record["history"],
        generated_at=record["generatedAt"],
        round_increment=block["roundIncrement"],
        program=source if model == CUSTOM_MODEL else None,
        grid=None if scaling["gridInferred"] else grid,
        # A build with backtest=False records no score, so only a recorded
        # score is recomputed.
        backtest=record["backtestScore"] is not None,
        legacy_endpoints=legacy_endpoints,
    )
    return json.loads(json.dumps(rebuilt.as_dict()))


def recorded_fields(record: dict[str, Any]) -> dict[tuple[str, ...], Any]:
    """A candidate's fields as replay compares them, keyed by their path.

    Each top-level field is one, keyed ``(name,)``, except that each entry of
    the posterior predictive block is its own field, keyed
    ``("posteriorPredictive", name)``. Paths keep the two levels apart, so a
    top-level key spelled ``"posteriorPredictive.seed"`` can't stand in for the
    block's seed.
    """

    fields: dict[tuple[str, ...], Any] = {
        (key,): value for key, value in record.items() if key != "posteriorPredictive"
    }
    block = record.get("posteriorPredictive")
    if isinstance(block, dict):
        fields.update(
            {("posteriorPredictive", key): value for key, value in block.items()}
        )
    elif "posteriorPredictive" in record:
        fields[("posteriorPredictive",)] = block
    return fields


PLAIN_KEY = re.compile(r"[A-Za-z0-9_]+")


def field_name(path: tuple[str, ...]) -> str:
    """Name a field for a mismatch report: ``posteriorPredictive.seed`` for an
    entry of the block, and a top-level key as written. A key that isn't plain
    ASCII letters, digits and underscores is JSON-quoted, at either level, with
    other characters escaped, so the report can't read as another field or as
    two."""

    return ".".join(
        key if PLAIN_KEY.fullmatch(key) else json.dumps(key) for key in path
    )


def replay_mismatches(
    record: dict[str, Any], *, legacy_endpoints: bool = False
) -> list[str]:
    """Replay a stanli record and name each field that differs from the rebuild.

    Fields compare as JSON text, so a string, a boolean or an integer where the
    builder writes a float differs, and so does a field only one side has.
    ``legacy_endpoints`` passes to :func:`replay_stanli_candidate`.
    """

    replayed = recorded_fields(
        replay_stanli_candidate(record, legacy_endpoints=legacy_endpoints)
    )
    recorded = recorded_fields(record)
    paths = [*replayed, *(path for path in recorded if path not in replayed)]

    def text(fields: dict[tuple[str, ...], Any], path: tuple[str, ...]) -> str | None:
        return json.dumps(fields[path], sort_keys=True) if path in fields else None

    return [
        field_name(path)
        for path in paths
        if text(replayed, path) != text(recorded, path)
    ]


def empirical_quantile(values: Sequence[float], probability: float) -> float:
    ordered = sorted(values)
    position = (len(ordered) - 1) * probability
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    weight = position - lower
    return ordered[lower] * (1 - weight) + ordered[upper] * weight


def backtest_stanli(
    model: str,
    history: Sequence[TimeSeriesObservation],
    *,
    program: str | None = None,
    grid: float | None = None,
    max_rows: int = BACKTEST_MAX_ROWS,
    target_data_point_id: str = "_backtest",
    legacy_endpoints: bool = False,
) -> BacktestScore | None:
    """Walk forward one step over the most recent ``max_rows`` cutoffs.

    Every cutoff fits with the full history's grid when ``grid`` is None.
    Each cutoff's seed comes from ``target_data_point_id`` and the cutoff, so
    two targets with the same history length draw different seeds. Each
    cutoff's fit takes ``legacy_endpoints`` too (see :func:`rounded_summary`).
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
            legacy_endpoints=legacy_endpoints,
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
