"""stanli model candidates: schema, invariants and agreement with statsmodels."""

from __future__ import annotations

import hashlib
import inspect
import json
import math
import os
import random
import statistics
import subprocess
import sys
from decimal import Decimal, localcontext
from importlib.util import find_spec
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from brier import stan_candidates
from brier.stan_candidates import (
    CUSTOM_MODEL,
    MIN_OBSERVATIONS,
    QUANTILE_LEVELS,
    STAN_PROGRAMS,
    backtest_stanli,
    build_stanli_candidate,
    model_key,
    observation_grid,
    program_sha256,
    resolve_program,
    standardization,
    stanli_seed,
)
from brier.timeseries import (
    TimeSeriesObservation,
    build_candidate_set,
    build_statsmodels_local_level_candidate,
    candidate_id,
    main,
    normalize_history,
)

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "run_time_series_models.py"
GENERATED_AT = "2026-11-02T00:00:00Z"

requires_stanli = pytest.mark.skipif(
    find_spec("stanli") is None, reason="stan extra missing"
)
requires_statsmodels = pytest.mark.skipif(
    find_spec("statsmodels") is None, reason="statsmodels extra missing"
)


def as_history(values: list[float]) -> list[dict]:
    return [
        {"period": f"t{index:03d}", "value": value}
        for index, value in enumerate(values)
    ]


def rounded_walk(length: int = 60, seed: int = 4) -> list[dict]:
    """A monthly rate printed on a 0.1 grid, so prints often repeat."""

    rng = random.Random(seed)
    value = 4.0
    values = []
    for _ in range(length):
        value += rng.gauss(0, 0.1)
        values.append(round(value, 1))
    return as_history(values)


def tied_walk(length: int = 48, seed: int = 1) -> list[dict]:
    """A 0.1-grid series whose print repeats in 40 of its 47 changes."""

    rng = random.Random(seed)
    value = 4.0
    values = []
    for _ in range(length):
        if rng.random() > 0.85:
            value += rng.choice([-1, 1]) * 0.1 * rng.choice([1, 1, 2])
        values.append(round(value, 1))
    return as_history(values)


def dyadic_walk(steps: list[int]) -> list[float]:
    """Prints on a 1/8 grid: every shift and power-of-two scaling is exact."""

    values = [16.0]
    for step in steps:
        values.append(values[-1] + step / 8)
    return values


def build(model: str = "stanli-rw-drift-t", history=None, **kwargs):
    return build_stanli_candidate(
        model=model,
        target_data_point_id="test.series",
        target_period="next",
        history=rounded_walk() if history is None else history,
        generated_at=GENERATED_AT,
        **kwargs,
    )


def predictive_quantiles(candidate) -> list[float]:
    return [row["value"] for row in candidate.posterior_predictive["quantiles"]]


# Pure-Python pieces: these run without the stan extra.


def test_observation_grid_reads_the_finest_decimal_place():
    assert observation_grid([3.9, 4.0, 4.1]) == pytest.approx(0.1)
    assert observation_grid([150.0, 160.0, 171.0]) == 1.0
    assert observation_grid([1.25, 1.5, 2.0]) == pytest.approx(0.01)
    assert observation_grid([0.00001, 0.00002]) == pytest.approx(1e-5)
    # Float noise does not shrink the grid, near zero or elsewhere.
    assert observation_grid([0.1 + 0.2]) == pytest.approx(0.1)
    assert observation_grid([5.1, 0.3 - (0.1 + 0.2)]) == pytest.approx(0.1)
    assert observation_grid([5.0] * 30 + [5.1, 5.000000000000001]) == (
        observation_grid([5.0] * 30 + [5.1, 5.0])
    )


@settings(deadline=None)
@given(
    places=st.integers(min_value=0, max_value=6),
    units=st.lists(
        st.integers(min_value=-(10**6), max_value=10**6), min_size=1, max_size=20
    ),
)
def test_observation_grid_divides_every_print(places, units):
    values = [float(f"{unit / 10**places:.{places}f}") for unit in units]
    grid = observation_grid(values)

    assert grid >= 10.0**-places * (1 - 1e-12)
    for value in values:
        assert abs(value - round(value / grid) * grid) <= 1e-9 * max(1, abs(value))


@settings(deadline=None)
@given(
    places=st.integers(min_value=0, max_value=6),
    units=st.lists(
        st.integers(min_value=-(10**6), max_value=10**6), min_size=1, max_size=20
    ),
    noise=st.lists(st.integers(min_value=-4, max_value=4), min_size=20, max_size=20),
)
def test_float_noise_leaves_the_grid_alone(places, units, noise):
    values = [float(f"{unit / 10**places:.{places}f}") for unit in units]
    largest = max(abs(value) for value in values)
    noisy = [value + step * 1e-15 * largest for value, step in zip(values, noise)]

    assert observation_grid(noisy) == observation_grid(values)


@settings(deadline=None)
@given(
    units=st.lists(
        st.integers(min_value=-(2**20), max_value=2**20), min_size=1, max_size=30
    ),
    power=st.integers(min_value=-8, max_value=8),
)
def test_standardization_is_positive_shift_free_and_scales_exactly(units, power):
    values = [unit / 1024 for unit in units]
    grid = 1 / 1024
    loc, scale = standardization(values, grid)
    assert loc == values[-1]
    assert scale > 0 and math.isfinite(scale)

    factor = 2.0**power
    scaled_loc, scaled_scale = standardization(
        [factor * value for value in values], factor * grid
    )
    assert scaled_loc == factor * loc
    assert scaled_scale == factor * scale
    # The values are multiples of 1/1024 below 2**11, so every shift is exact.
    shifted = [value + 1000 for value in values]
    assert standardization(shifted, grid) == (loc + 1000, scale)


@settings(deadline=None)
@given(
    start=st.integers(min_value=-(2**12), max_value=2**12),
    step=st.integers(min_value=-64, max_value=64),
    length=st.integers(min_value=3, max_value=40),
    shift=st.integers(min_value=-1000, max_value=1000),
    power=st.integers(min_value=-8, max_value=8),
)
def test_constant_changes_set_a_scale_that_ignores_the_level(
    start, step, length, shift, power
):
    # Flat and constant-drift histories zero both deviations of the changes,
    # so the scale falls back to the change, then the grid, never the level.
    values = [(start + step * index) / 8 for index in range(length)]
    grid = 0.125
    _, scale = standardization(values, grid)

    assert scale == (abs(step) / 8 if step else grid)
    assert standardization([value + shift for value in values], grid)[1] == scale
    factor = 2.0**power
    assert (
        standardization([factor * value for value in values], factor * grid)[1]
        == factor * scale
    )


@pytest.mark.parametrize(
    ("tenths", "expected"),
    [
        ([40] * 6, 0.1),
        ([40 + index for index in range(6)], 0.1),
        ([3, 4, 5, 6, 7, 8, 8], None),
    ],
    ids=["flat", "drift", "one-repeat"],
)
@pytest.mark.parametrize("shift", [100, 1000, 10**6])
def test_decimal_float_error_stays_under_the_threshold_at_normal_scale(
    tenths, expected, shift
):
    # 4.1 - 4.0 and 104.1 - 104.0 are both one step of 0.1, yet differ in the
    # 14th digit. Those residues once set the scale at about 1e-16, growing
    # with the level, in 45 walk-forward fits of the 36-print backtest.
    values = [tenth / 10 for tenth in tenths]
    _, scale = standardization(values, 0.1)
    _, shifted = standardization([(tenth + 10 * shift) / 10 for tenth in tenths], 0.1)

    assert scale > 0.01
    if expected is not None:
        assert scale == pytest.approx(expected, rel=1e-9)
    assert shifted == pytest.approx(scale, rel=1e-9)


@settings(deadline=None)
@given(
    tenths=st.lists(st.integers(min_value=-3, max_value=3), min_size=1, max_size=30),
    start=st.integers(min_value=-1000, max_value=1000),
    shift=st.integers(min_value=-(10**6), max_value=10**6),
)
def test_shifting_a_decimal_history_keeps_its_scale(tenths, start, shift):
    levels = [start]
    for step in tenths:
        levels.append(levels[-1] + step)
    base = standardization([level / 10 for level in levels], 0.1)[1]
    moved = standardization([(level + shift) / 10 for level in levels], 0.1)[1]

    assert base > 0.01
    assert moved == pytest.approx(base, rel=1e-9)


def test_a_shift_can_push_a_real_deviation_under_the_noise_threshold():
    # The threshold is 1e-12 of the largest print, so a large enough shift
    # hides a deviation even when it keeps every change exact.
    _, base = standardization([0.0, 0.0, 1.0], 0.1)
    _, small = standardization([2.0**20, 2.0**20, 2.0**20 + 1], 0.1)
    _, large = standardization([1e12, 1e12, 1e12 + 1], 0.1)

    assert base == small == pytest.approx(0.7413)
    assert large == 0.1

    # The threshold applies to the median and mean absolute deviations, not to
    # each change: every nonzero deviation here is 1, above 2**39 * 1e-12.
    history = [0.0, 0.0, 1.0, 2.0, 4.0]
    _, base = standardization(history, 0.1)
    _, shifted = standardization([value + 2.0**39 for value in history], 0.1)

    assert base == pytest.approx(0.7413)
    assert shifted == 0.1


def test_the_mad_check_compares_the_scaled_terms():
    # The MAD, 7.000000000000001e-06, exceeds the threshold of 7e-06, but
    # 1.4826 times each rounds to the same float, so the mean absolute
    # deviation sets the scale.
    _, scale = standardization([0.0, 0.0, 1.4000000000000001e-05], 7.0)

    assert scale == math.sqrt(math.pi / 2) * 7.000000000000001e-06


def test_float_error_counts_once_the_threshold_rounds_to_zero():
    # Exact decimal prints of a half, one and a half and two and a half times
    # the smallest positive float take equal decimal steps, but they parse to
    # 0, 1e-323 and 1e-323. Below about 2.5e-312 the threshold rounds to 0, at
    # a grid of 0 and at the grid inferred for these prints, so the float error
    # sets the scale.
    with localcontext() as context:
        context.prec = 1200
        smallest = Decimal(2) ** -1074
        exact = [smallest * k / 2 for k in (1, 3, 5)]
        assert exact[1] - exact[0] == exact[2] - exact[1]
    prints = [float(value) for value in exact]

    assert prints == [0.0, 1e-323, 1e-323]
    assert standardization(prints, 0.0) == (1e-323, 5e-324)
    grid = observation_grid(prints)
    assert grid > 0 and grid * 1e-6 == 0.0
    assert standardization(prints, grid) == (1e-323, 5e-324)


def test_float_error_can_count_at_a_one_ulp_threshold():
    # Exact decimal prints near 2.96e-312 take two equal steps of 1001 units of
    # the smallest positive float, then repeat. They sit halfway between
    # floats, so the float changes are 1002, 1000 and 0 units. The threshold
    # rounds to one unit, and the float error gives a MAD of two units, which
    # counts.
    with localcontext() as context:
        context.prec = 1200
        unit = Decimal(2) ** -1074
        start = Decimal(6 * 10**11) + Decimal(1) / 2
        exact = [(start + 1001 * k) * unit for k in (0, 1, 2)]
        exact.append(exact[-1])
        assert [(b - a) / unit for a, b in zip(exact, exact[1:])] == [1001, 1001, 0]
    prints = [float(value) for value in exact]
    grid = observation_grid(prints)

    assert 1e-12 * max(prints) == 5e-324 and grid * 1e-6 == 0.0
    assert standardization(prints, 0.0) == (prints[-1], 1.5e-323)
    assert standardization(prints, grid) == (prints[-1], 1.5e-323)


def test_float_error_can_push_a_deviation_just_under_the_threshold_over_it():
    # The exact changes are 2e-7 and 0, so the exact MAD is 1e-7, just under
    # the threshold of about 1.000001e-7. The float first change is slightly
    # larger, and the float MAD clears the threshold, so the scale comes from
    # the MAD instead of the absolute first change.
    texts = ("100000.123456", "100000.1234562", "100000.1234562")
    exact = [Decimal(text) for text in texts]
    changes = [b - a for a, b in zip(exact, exact[1:])]
    assert changes == [Decimal("2e-7"), 0]
    prints = [float(text) for text in texts]
    grid = observation_grid(prints)
    threshold = max(1e-6 * grid, 1e-12 * max(prints))

    assert grid == 1e-6 and 1e-7 < threshold < 1.0000013e-7
    for g in (0.0, grid):
        _, scale = standardization(prints, g)
        assert 1.4826 * threshold < scale == 1.4826 * ((prints[1] - prints[0]) / 2)


def test_float_error_cannot_make_a_zero_deviation_count_at_normal_scale():
    # The same equal decimal steps at a normal scale differ only by float
    # error, which stays under the threshold, so the scale falls back to the
    # absolute first change, which still carries its own float error.
    prints = [float(text) for text in ("0.05", "0.15", "0.25")]
    _, scale = standardization(prints, 0.1)

    assert prints[1] - prints[0] != prints[2] - prints[1]
    assert scale == abs(prints[1] - prints[0])
    assert scale != 0.1


@pytest.mark.parametrize(
    "history",
    [
        [-1e308, 0.0, 1e308],
        [-1.5e308, -5e307, 5e307, 1.5e308],
        [-1e308, 1e308],
        [1.0, -1e308, 1e308, 1.0],
    ],
    ids=["median", "mean", "one-change", "finite-fallback"],
)
def test_a_history_whose_change_or_scale_overflows_a_float_is_refused(history):
    # In each history a change overflows a float, or float overflow in the
    # arithmetic on the changes makes the scale infinite. The last history's
    # middle change is infinite, though without the change check its scale
    # would fall back to 1e308.
    with pytest.raises(ValueError, match="overflow a float"):
        standardization(history, 0.0)


def test_the_builder_refuses_a_history_whose_change_overflows_a_float():
    with pytest.raises(ValueError, match="overflow a float"):
        build(history=as_history([1.0, -1e308, 1e308, 1.0]), backtest=False)


def test_the_builder_refuses_a_history_whose_standardized_prints_overflow():
    # The changes and the scale are finite, but the first print's distance from
    # the last overflows a float.
    history = [-9e307, -4e307, 2e307, 9e307]
    loc, scale = standardization(history, 0.0)
    assert math.isfinite(scale) and history[0] - loc == -math.inf
    with pytest.raises(ValueError, match="standardized prints overflow a float"):
        build(history=as_history(history), backtest=False)


def test_power_of_two_scaling_is_exact_only_in_the_normal_range():
    history = [0.0, 0.0, 1.0]
    assert standardization([2.0 * value for value in history], 0.0)[1] == (
        2.0 * standardization(history, 0.0)[1]
    )
    # These changes are subnormal, so 1.4826 times the MAD rounds to fewer
    # bits than it keeps once the changes are doubled.
    tiny = [0.0, 0.0, 1e-308]
    doubled = standardization([2.0 * value for value in tiny], 0.0)[1]

    assert doubled != 2.0 * standardization(tiny, 0.0)[1]


@pytest.mark.parametrize(
    "level, increment", [(1e14, 0.0001), (-1e14, 0.0001), (0.0, 1e-12), (1e300, 1.0)]
)
def test_rounded_endpoints_bracket_the_point_where_the_increment_cannot(
    level, increment
):
    # At 1e14 the floats sit 0.0156 apart, so a 0.0001 step moves nothing.
    point, p10, p90, p05, p95 = stan_candidates.rounded_summary(
        dict.fromkeys(QUANTILE_LEVELS, level), increment
    )

    assert point == level
    assert p05 <= p10 < point < p90 <= p95
    if abs(level) == 1e14:
        assert (p10, p90) == (
            math.nextafter(level, -math.inf),
            math.nextafter(level, math.inf),
        )


def test_rounded_endpoints_refuse_to_leave_the_float_range():
    with pytest.raises(ValueError, match="not finite"):
        stan_candidates.rounded_summary(
            dict.fromkeys(QUANTILE_LEVELS, sys.float_info.max), None
        )
    with pytest.raises(ValueError, match="too large to round"):
        stan_candidates.rounded_summary(dict.fromkeys(QUANTILE_LEVELS, 1e300), 1e-12)


def test_resolve_program_guards_custom_and_builtin_names():
    with pytest.raises(ValueError, match="needs a Stan program"):
        resolve_program(CUSTOM_MODEL, None)
    with pytest.raises(ValueError, match="needs a Stan program"):
        resolve_program(CUSTOM_MODEL, "   ")
    with pytest.raises(ValueError, match="built-in program"):
        resolve_program("stanli-rw-drift-t", "data {}")
    with pytest.raises(ValueError, match="Unsupported stanli model"):
        resolve_program("stanli-nope", None)
    assert resolve_program("stanli-ar1-t", None) == STAN_PROGRAMS["stanli-ar1-t"]


@pytest.mark.parametrize(
    "opening",
    [
        "generated quantities {\n#include gen.stan\n",
        "generated quantities {\n  #include <gen.stan>\n",
        'generated quantities {\n\t#include "gen.stan"\n',
        "generated quantities { #include gen.stan\n",
        "generated quantities {\n/* x */ #include gen.stan\n",
        "generated quantities {\n\f#include gen.stan\n",
        "generated quantities {\r#include gen.stan\r",
        "generated quantities {\n// #include gen.stan\n",
    ],
    ids=[
        "line-start",
        "indented",
        "tab",
        "mid-line",
        "after-comment",
        "form-feed",
        "cr-only",
        "commented",
    ],
)
def test_custom_programs_must_be_one_file(opening):
    # The candidate JSON records the source, not the files it includes. stanc
    # reads #include wherever a token can start, so the runner refuses the
    # text anywhere, a comment included.
    source = STAN_PROGRAMS["stanli-ar1-t"].replace("generated quantities {", opening, 1)
    assert source != STAN_PROGRAMS["stanli-ar1-t"]
    with pytest.raises(ValueError, match="must be one file"):
        resolve_program(CUSTOM_MODEL, source)


@pytest.mark.parametrize("model", sorted(STAN_PROGRAMS))
def test_builtin_programs_declare_the_shared_data_and_y_next(model):
    source = STAN_PROGRAMS[model]
    for declaration in (
        "int<lower=3> N;",
        "vector[N] y_std;",
        "real y_loc;",
        "real<lower=0> y_scale;",
        "real<lower=0> y_grid;",
        "real y_next",
    ):
        assert declaration in source


@pytest.mark.parametrize("model", sorted(MIN_OBSERVATIONS))
def test_short_histories_fail_before_sampling(model):
    minimum = MIN_OBSERVATIONS[model]
    program = STAN_PROGRAMS["stanli-rw-drift-t"] if model == CUSTOM_MODEL else None
    with pytest.raises(ValueError, match=f"at least {minimum} observations"):
        build(model, history=rounded_walk(minimum - 1), program=program)


def test_grid_must_be_a_finite_non_negative_increment():
    for grid in (-0.1, math.inf, math.nan):
        with pytest.raises(ValueError, match="grid"):
            build(history=rounded_walk(8), grid=grid, backtest=False)


def test_missing_stanli_raises_an_install_hint(monkeypatch):
    monkeypatch.setitem(sys.modules, "stanli", None)
    with pytest.raises(RuntimeError, match="stan extra"):
        build(history=rounded_walk(8), backtest=False)


def test_default_models_leave_stanli_opt_in():
    default = inspect.signature(build_candidate_set).parameters["models"].default
    assert default == ("persistence", "statsmodels-local-level")


@requires_statsmodels
def test_cli_default_models_leave_stanli_opt_in(capsys):
    assert (
        main(
            [
                "--target-id",
                "test.series",
                "--target-period",
                "next",
                "--history-json",
                json.dumps(rounded_walk(12)),
                "--generated-at",
                GENERATED_AT,
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)

    assert [candidate["modelName"] for candidate in payload["candidates"]] == [
        "persistence.last_print",
        "sarimax_local_level_drift",
    ]


def test_cli_prints_a_builtin_program(capsys):
    assert main(["--print-stan-program", "stanli-ar1-t"]) == 0
    assert capsys.readouterr().out == STAN_PROGRAMS["stanli-ar1-t"]
    assert main(["--print-stan-program=stanli-rw-drift-t"]) == 0
    assert capsys.readouterr().out == STAN_PROGRAMS["stanli-rw-drift-t"]


@pytest.mark.parametrize(
    "extra",
    [
        ["--models", "stanli-custom"],
        ["--models", "persistence", "--stan-file", "program.stan"],
    ],
)
def test_cli_pairs_stan_file_with_the_custom_model(extra, capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(
            [
                "--target-id",
                "test.series",
                "--target-period",
                "next",
                "--history-json",
                "[]",
                *extra,
            ]
        )
    assert exit_info.value.code == 2
    assert "--stan-file and the stanli-custom model go together" in (
        capsys.readouterr().err
    )


# Sampling: these need the stan extra.


@requires_stanli
@pytest.mark.parametrize("model", sorted(STAN_PROGRAMS))
def test_candidate_reports_ordered_posterior_predictive_quantiles(model):
    candidate = build(model)
    payload = json.loads(json.dumps(candidate.as_dict()))
    posterior = payload["posteriorPredictive"]
    quantiles = [row["value"] for row in posterior["quantiles"]]

    assert [row["probability"] for row in posterior["quantiles"]] == list(
        QUANTILE_LEVELS
    )
    assert quantiles == sorted(quantiles)
    assert payload["library"] == "stanli"
    assert payload["libraryVersion"] == "0.25.0"
    assert payload["intervalMethod"] == "posterior_predictive"
    # Unrounded, the point is the predictive median and the 80% interval its
    # 10th and 90th percentiles.
    assert payload["pointEstimate"] == quantiles[QUANTILE_LEVELS.index(0.5)]
    assert payload["interval80"]["lower"] == quantiles[QUANTILE_LEVELS.index(0.1)]
    assert payload["interval80"]["upper"] == quantiles[QUANTILE_LEVELS.index(0.9)]
    assert (
        payload["interval90"]["lower"]
        <= payload["interval80"]["lower"]
        < payload["pointEstimate"]
        < payload["interval80"]["upper"]
        <= payload["interval90"]["upper"]
    )
    assert posterior["draws"] == 4000
    assert posterior["standardization"]["yGrid"] == pytest.approx(0.1)
    assert posterior["standardization"]["gridInferred"] is True
    assert posterior["roundIncrement"] is None
    assert posterior["program"]["source"] == STAN_PROGRAMS[model]
    assert (
        posterior["program"]["sha256"]
        == hashlib.sha256(STAN_PROGRAMS[model].encode()).hexdigest()
    )
    assert payload["backtestScore"]["rows"] == 24


@requires_stanli
def test_rounded_candidates_strictly_bracket_the_point():
    candidate = build(history=tied_walk(), round_increment=0.1, backtest=False)
    for value in (candidate.point_estimate, candidate.p10, candidate.p90):
        assert value == round(value, 1)
    assert candidate.p10 < candidate.point_estimate < candidate.p90
    assert candidate.interval90.lower <= candidate.p10
    assert candidate.interval90.upper >= candidate.p90


@requires_stanli
def test_same_inputs_give_identical_candidates():
    assert build(backtest=False).as_dict() == build(backtest=False).as_dict()


@requires_stanli
@settings(max_examples=8, deadline=None)
@given(
    steps=st.lists(st.integers(min_value=-8, max_value=8), min_size=5, max_size=30),
    power=st.integers(min_value=-4, max_value=4),
    model=st.sampled_from(sorted(STAN_PROGRAMS)),
)
def test_scaling_history_and_grid_scales_the_forecast_exactly(steps, power, model):
    values = dyadic_walk(steps)
    factor = 2.0**power
    base = build(model, history=as_history(values), grid=0.125, backtest=False)
    scaled = build(
        model,
        history=as_history([factor * value for value in values]),
        grid=factor * 0.125,
        backtest=False,
    )

    assert predictive_quantiles(scaled) == [
        factor * value for value in predictive_quantiles(base)
    ]


@requires_stanli
@settings(max_examples=8, deadline=None)
@given(
    steps=st.lists(st.integers(min_value=-8, max_value=8), min_size=5, max_size=30),
    shift=st.integers(min_value=-1000, max_value=1000),
    model=st.sampled_from(sorted(STAN_PROGRAMS)),
)
def test_shifting_history_shifts_the_forecast(steps, shift, model):
    values = dyadic_walk(steps)
    base = build(model, history=as_history(values), grid=0.125, backtest=False)
    shifted = build(
        model,
        history=as_history([value + shift for value in values]),
        grid=0.125,
        backtest=False,
    )

    for original, moved in zip(
        predictive_quantiles(base), predictive_quantiles(shifted)
    ):
        assert moved == pytest.approx(
            original + shift, rel=0, abs=1e-9 * (1 + abs(original) + abs(shift))
        )


@requires_stanli
@pytest.mark.parametrize("model", sorted(STAN_PROGRAMS))
@pytest.mark.parametrize(
    "values",
    [[4.0] * 6, [4.0 + 0.25 * index for index in range(6)]],
    ids=["flat", "drift"],
)
def test_shifting_a_flat_or_constant_drift_history_shifts_the_forecast(model, values):
    # These histories reach the scale's fallbacks, which once read the level.
    base = build(model, history=as_history(values), grid=0.125, backtest=False)
    shifted = build(
        model,
        history=as_history([value + 100 for value in values]),
        grid=0.125,
        backtest=False,
    )

    assert (
        shifted.posterior_predictive["standardization"]["yScale"]
        == (base.posterior_predictive["standardization"]["yScale"])
    )
    for original, moved in zip(
        predictive_quantiles(base), predictive_quantiles(shifted)
    ):
        assert moved == pytest.approx(
            original + 100, rel=0, abs=1e-9 * (101 + abs(original))
        )


@requires_stanli
@pytest.mark.parametrize("model", sorted(STAN_PROGRAMS))
def test_repeated_prints_do_not_collapse_the_forecast(model):
    # 40 of 47 changes repeat the print. Without the rounding term the
    # Student-t likelihood is unbounded as its scale goes to zero (see the
    # next test).
    history = tied_walk()
    values = [row["value"] for row in history]
    assert sum(a == b for a, b in zip(values, values[1:])) == 40

    candidate = build(model, history=history, backtest=False)
    quantiles = dict(zip(QUANTILE_LEVELS, predictive_quantiles(candidate)))
    sampler = candidate.posterior_predictive["sampler"]

    assert quantiles[0.95] - quantiles[0.05] >= 0.1
    assert sampler["divergences"] == 0
    assert sampler["nonFiniteRhat"] == 0
    assert sampler["maxRhat"] <= stan_candidates.MAX_RHAT
    assert not stan_candidates.sampler_failed(sampler)


@requires_stanli
@pytest.mark.parametrize("model", sorted(STAN_PROGRAMS))
def test_without_the_rounding_term_repeated_prints_collapse_and_warn(model):
    # A grid of 0 drops the rounding term, so the same series collapses onto
    # the last print, and the diagnostics have to say so.
    candidate = build(model, history=tied_walk(), grid=0.0, backtest=False)
    quantiles = predictive_quantiles(candidate)

    assert quantiles[-1] - quantiles[0] < 0.01
    assert stan_candidates.sampler_failed(candidate.posterior_predictive["sampler"])
    assert stan_candidates.SAMPLER_WARNING in candidate.diagnostics


@requires_stanli
@requires_statsmodels
@pytest.mark.parametrize("seed", [7, 8, 9])
def test_random_walk_program_agrees_with_sarimax_on_gaussian_steps(seed):
    # On 150 Gaussian steps with drift, the Student-t random walk should
    # reproduce SARIMAX(0,1,0)'s forecast. Tolerances are about three Monte
    # Carlo standard errors of a 4000-draw quantile.
    rng = random.Random(seed)
    values = [50.0]
    for _ in range(149):
        values.append(values[-1] + 0.2 + rng.gauss(0, 1))
    history = as_history(values)
    step_sd = statistics.stdev([b - a for a, b in zip(values, values[1:])])

    stan = build(history=history, backtest=False)
    sarimax = build_statsmodels_local_level_candidate(
        target_data_point_id="test.series",
        target_period="next",
        history=history,
        generated_at=GENERATED_AT,
        backtest=False,
    )
    quantiles = dict(zip(QUANTILE_LEVELS, predictive_quantiles(stan)))

    assert quantiles[0.5] == pytest.approx(sarimax.point_estimate, abs=0.1 * step_sd)
    assert quantiles[0.1] == pytest.approx(sarimax.interval80.lower, abs=0.15 * step_sd)
    assert quantiles[0.9] == pytest.approx(sarimax.interval80.upper, abs=0.15 * step_sd)


@requires_stanli
def test_custom_program_runs_and_records_its_source():
    source = STAN_PROGRAMS["stanli-ar1-t"]
    custom = build(CUSTOM_MODEL, program=source, backtest=False)
    builtin = build("stanli-ar1-t", backtest=False)

    assert custom.model_name == CUSTOM_MODEL
    assert custom.posterior_predictive["program"]["source"] == source
    assert custom.candidate_id != builtin.candidate_id
    assert custom.posterior_predictive["seed"] != builtin.posterior_predictive["seed"]


CUSTOM_PARAMETERS = """
parameters {
  real mu;
}
model {
  mu ~ normal(0, 1);
}
"""


@requires_stanli
@pytest.mark.parametrize(
    "source, message",
    [
        (stan_candidates._DATA_BLOCK + CUSTOM_PARAMETERS, "must define"),
        ("data { int N; } parameters { real mu } model { }", "failed to compile"),
        (
            "data { int K; }" + CUSTOM_PARAMETERS + "generated quantities "
            "{ real y_next = mu; }",
            "missing data for K",
        ),
        (
            stan_candidates._DATA_BLOCK
            + CUSTOM_PARAMETERS
            + "generated quantities { real y_next = positive_infinity(); }",
            "must all be finite",
        ),
        (
            stan_candidates._DATA_BLOCK
            + CUSTOM_PARAMETERS
            + "generated quantities { vector[2] y_next = [mu, mu]'; }",
            "must be a scalar",
        ),
        (
            # Two modes the chains split between; the R-hat check skips
            # y_next, so it must not be a parameter.
            stan_candidates._DATA_BLOCK
            + "parameters { real y_next; } model { target += log_mix(0.5, "
            "normal_lpdf(y_next | -50, 1), normal_lpdf(y_next | 50, 1)); }",
            "declared in parameters",
        ),
    ],
)
def test_bad_custom_programs_raise_value_errors(source, message):
    with pytest.raises(ValueError, match=message):
        build(CUSTOM_MODEL, history=rounded_walk(8), program=source, backtest=False)


@requires_stanli
def test_backtest_walks_the_last_24_cutoffs():
    score = build(history=rounded_walk(40)).backtest_score

    assert score.method == "walk_forward_1_step"
    assert score.rows == 24
    assert 0 <= score.interval80_coverage <= 1
    assert score.mean_absolute_error >= 0
    assert score.mean_interval80_width > 0


def test_backtest_needs_a_held_out_print():
    history = normalize_history(rounded_walk(3))
    assert backtest_stanli("stanli-rw-drift-t", history) is None


@requires_stanli
def test_cli_emits_stanli_candidates(tmp_path):
    history_file = tmp_path / "history.json"
    history_file.write_text(json.dumps(rounded_walk(30)))
    stan_file = tmp_path / "custom.stan"
    stan_file.write_text(STAN_PROGRAMS["stanli-ar1-diff-t"])
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        [str(ROOT), *filter(None, [env.get("PYTHONPATH")])]
    )

    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--target-id",
            "test.series",
            "--target-period",
            "next",
            "--history-file",
            str(history_file),
            "--models",
            "persistence,stanli-rw-drift-t,stanli-custom",
            "--stan-file",
            str(stan_file),
            "--round-increment",
            "0.1",
            "--generated-at",
            GENERATED_AT,
        ],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    payload = json.loads(result.stdout)

    assert [candidate["modelName"] for candidate in payload["candidates"]] == [
        "persistence.last_print",
        "stanli-rw-drift-t",
        CUSTOM_MODEL,
    ]
    for candidate in payload["candidates"][1:]:
        assert candidate["intervalMethod"] == "posterior_predictive"
        assert candidate["posteriorPredictive"]["draws"] == 4000
        assert candidate["pointEstimate"] == round(candidate["pointEstimate"], 1)


def replay_record(model: str = "stanli-rw-drift-t", program=None, **kwargs) -> dict:
    """A candidate as a trace would hold it, after a JSON round trip."""

    candidate = build(
        model, history=rounded_walk(30), program=program, backtest=False, **kwargs
    )
    return json.loads(json.dumps(candidate.as_dict()))


@requires_stanli
@pytest.mark.parametrize(
    "model, program",
    [
        *[(model, None) for model in STAN_PROGRAMS],
        (CUSTOM_MODEL, STAN_PROGRAMS["stanli-ar1-t"]),
    ],
)
def test_replay_reproduces_every_published_field_from_the_json_alone(model, program):
    # A rounded forecast still records unrounded quantiles.
    record = replay_record(model, program, round_increment=0.1)

    assert stan_candidates.replay_mismatches(record) == []
    replayed = stan_candidates.replay_stanli_candidate(record)
    assert json.dumps(replayed, sort_keys=True) == json.dumps(record, sort_keys=True)


def drop_quantiles(record):
    record["posteriorPredictive"]["quantiles"] = []


def keep_one_quantile(record):
    block = record["posteriorPredictive"]
    block["quantiles"] = block["quantiles"][9:10]


def pick_a_seed(record):
    record["posteriorPredictive"]["seed"] = 123


def rename_the_candidate(record):
    record["candidateId"] = "model_candidate.0000000000000000"


def triple_the_scale(record):
    record["posteriorPredictive"]["standardization"]["yScale"] *= 3


def move_the_last_print(record):
    record["history"][-1]["value"] += 0.1


def coarsen_the_inferred_grid(record):
    record["posteriorPredictive"]["standardization"]["yGrid"] = 0.5


def relabel_the_program(record):
    record["posteriorPredictive"]["program"]["name"] = "stanli-ar1-t"


def edit_the_source(record):
    record["posteriorPredictive"]["program"]["source"] += "\n"


def rehash(record):
    program = record["posteriorPredictive"]["program"]
    program["sha256"] = hashlib.sha256(program["source"].encode()).hexdigest()


def swap_in_another_program(record):
    # A forecast near 77 under the built-in's name, with a matching hash.
    program = record["posteriorPredictive"]["program"]
    program["source"] = program["source"].replace(
        "real y_next = y_loc", "real y_next = 77 + y_loc"
    )
    rehash(record)


def shorten_the_sampler(record):
    record["posteriorPredictive"].update(chains=6, warmup=0, samplesPerChain=10)


@requires_stanli
@pytest.mark.parametrize(
    "tamper, message",
    [
        (drop_quantiles, "19 levels"),
        (keep_one_quantile, "19 levels"),
        (pick_a_seed, "seed does not follow"),
        (rename_the_candidate, "candidate id does not follow"),
        (triple_the_scale, "standardization does not follow"),
        (move_the_last_print, "standardization does not follow"),
        (coarsen_the_inferred_grid, "inferred grid does not follow"),
        (relabel_the_program, "program name"),
        (edit_the_source, "does not match its recorded hash"),
        (swap_in_another_program, "not this version's built-in"),
        (shorten_the_sampler, "sampler settings"),
    ],
)
def test_replay_refuses_a_record_no_build_could_produce(tamper, message):
    # Each check runs before the refit, so copying a forged fit's quantiles
    # into the record cannot get past it.
    record = replay_record()
    tamper(record)

    with pytest.raises(ValueError, match=message):
        stan_candidates.replay_stanli_candidate(record)


@requires_stanli
@pytest.mark.parametrize(
    "field, tamper",
    [
        ("pointEstimate", lambda record: record.update(pointEstimate=0.0)),
        ("quantiles", lambda record: record["quantiles"].update(p10=0.0)),
        ("interval80", lambda record: record["interval80"].update(lower=0.0)),
        ("interval90", lambda record: record["interval90"].update(upper=99.0)),
        (
            "diagnostics",
            lambda record: record["diagnostics"].append(
                stan_candidates.SAMPLER_WARNING
            ),
        ),
        (
            "posteriorPredictive.draws",
            lambda record: record["posteriorPredictive"].update(draws=3999),
        ),
        (
            "posteriorPredictive.quantiles",
            lambda record: record["posteriorPredictive"]["quantiles"][0].update(
                value=0.0
            ),
        ),
        (
            "posteriorPredictive.sampler",
            lambda record: record["posteriorPredictive"]["sampler"].update(
                divergences=0, maxRhat=1.0
            ),
        ),
        ("libraryVersion", lambda record: record.update(libraryVersion="0.0.1")),
        ("trainCutoff", lambda record: record.update(trainCutoff="t999")),
        ("calibrationN", lambda record: record.update(calibrationN=99)),
        (
            "intervalMethod",
            lambda record: record.update(intervalMethod="split_conformal"),
        ),
    ],
)
def test_replay_names_each_edited_field(field, tamper):
    record = replay_record()
    tamper(record)

    assert stan_candidates.replay_mismatches(record) == [field]


def stringify_the_history(record):
    for point in record["history"]:
        point["value"] = str(point["value"])


def note_a_revision_on_every_print(record):
    for point in record["history"]:
        point["revised"] = 99.0


def carry_an_include_map(record):
    record["posteriorPredictive"]["program"]["includes"] = {"gen.stan": "..."}


@requires_stanli
@pytest.mark.parametrize(
    "field, tamper",
    [
        ("history", stringify_the_history),
        ("history", note_a_revision_on_every_print),
        (
            "posteriorPredictive.chains",
            lambda record: record["posteriorPredictive"].update(chains=4.0),
        ),
        (
            "posteriorPredictive.seed",
            lambda record: record["posteriorPredictive"].update(
                seed=float(record["posteriorPredictive"]["seed"])
            ),
        ),
        ("calibrationN", lambda record: record.update(calibrationN=30.0)),
        ("schemaVersion", lambda record: record.update(schemaVersion="bogus_v9")),
        (
            "pointEstimateOverride",
            lambda record: record.update(pointEstimateOverride=77),
        ),
        ("posteriorPredictive.program", carry_an_include_map),
        (
            '"posteriorPredictive.seed"',
            lambda record: record.update({"posteriorPredictive.seed": "bogus seed"}),
        ),
        (
            'posteriorPredictive."program.sha256"',
            lambda record: record["posteriorPredictive"].update(
                {"program.sha256": "x"}
            ),
        ),
        ('""', lambda record: record.update({"": 1})),
        ('"a\\nb"', lambda record: record.update({"a\nb": 1})),
        (
            '"posteriorPredictive\\u2024seed"',
            lambda record: record.update({"posteriorPredictive\u2024seed": 1}),
        ),
    ],
    ids=[
        "string-prints",
        "extra-print-key",
        "float-chains",
        "float-seed",
        "float-count",
        "schema",
        "extra-field",
        "include-map",
        "dotted-extra-field",
        "dotted-nested-field",
        "empty-key",
        "newline-key",
        "lookalike-dot-key",
    ],
)
def test_replay_flags_a_value_the_builder_would_type_or_name_differently(field, tamper):
    # Python's == calls 4.0 and 4 equal, and float() reads "1.3"; the builder
    # writes neither, so replay compares each field as JSON text.
    record = replay_record()
    tamper(record)

    assert stan_candidates.replay_mismatches(record) == [field]


@requires_stanli
def test_replay_passes_a_python_build_from_integer_prints(tmp_path, capsys):
    # Observation objects keep a Python int; the record must hold what replay
    # reads back from JSON, a float.
    history = [
        TimeSeriesObservation(period=f"t{index:03d}", value=value)
        for index, value in enumerate([4, 4, 5, 5, 6, 5, 6, 7])
    ]
    candidate = build(history=history, backtest=False)
    record = json.loads(json.dumps(candidate.as_dict()))

    assert [point["value"] for point in record["history"]] == [
        4.0,
        4.0,
        5.0,
        5.0,
        6.0,
        5.0,
        6.0,
        7.0,
    ]
    assert all(isinstance(point["value"], float) for point in record["history"])
    assert stan_candidates.replay_mismatches(record) == []
    path = tmp_path / "candidate.json"
    path.write_text(json.dumps(record))
    assert main(["--replay-stanli", str(path)]) == 0
    assert "replayed exactly" in capsys.readouterr().out


@requires_stanli
def test_replay_refuses_a_grid_flag_that_is_not_a_boolean():
    record = replay_record()
    record["posteriorPredictive"]["standardization"]["gridInferred"] = "no"

    with pytest.raises(ValueError, match="gridInferred must be true or false"):
        stan_candidates.replay_stanli_candidate(record)


@requires_stanli
@pytest.mark.parametrize(
    "include", ["#include gen.stan\n", "/* x */ #include gen.stan\n"]
)
def test_replay_refuses_a_custom_program_that_includes_a_file(include):
    record = replay_record(CUSTOM_MODEL, STAN_PROGRAMS["stanli-ar1-t"])
    program = record["posteriorPredictive"]["program"]
    program["source"] = include + program["source"]
    rehash(record)
    record["candidateId"] = stan_candidates.candidate_id(
        record["targetDataPointId"],
        record["targetPeriod"],
        "stanli",
        stan_candidates.model_key(CUSTOM_MODEL, program["source"]),
        normalize_history(record["history"]),
    )

    with pytest.raises(ValueError, match="must be one file"):
        stan_candidates.replay_stanli_candidate(record)


@requires_stanli
def test_replay_recomputes_a_recorded_walk_forward_score():
    candidate = build(history=rounded_walk(9))
    record = json.loads(json.dumps(candidate.as_dict()))
    assert record["backtestScore"]["rows"] == 6

    assert stan_candidates.replay_mismatches(record) == []
    record["backtestScore"]["meanAbsoluteError"] = 0.0
    assert stan_candidates.replay_mismatches(record) == ["backtestScore"]


@requires_stanli
def test_replay_never_passes_an_edited_earlier_print():
    record = replay_record()
    record["history"][5]["value"] += 0.1

    try:
        mismatched = stan_candidates.replay_mismatches(record)
    except ValueError:
        return
    assert mismatched


@requires_stanli
def test_replay_refits_with_a_supplied_grid_and_flags_an_edited_one():
    history = as_history(dyadic_walk([1, -2, 0, 3, 1, 0, -1, 2, 0, 1]))
    record = json.loads(
        json.dumps(build(history=history, grid=0.125, backtest=False).as_dict())
    )

    assert record["posteriorPredictive"]["standardization"]["gridInferred"] is False
    assert stan_candidates.replay_mismatches(record) == []
    record["posteriorPredictive"]["standardization"]["yGrid"] = 0.5
    assert "posteriorPredictive.quantiles" in stan_candidates.replay_mismatches(record)


@pytest.mark.parametrize(
    "payload, message",
    [
        ({"candidates": None}, "candidates in"),
        ({"candidates": {"modelName": "stanli-ar1-t"}}, "is dict, not a list"),
        ({"candidates": [{"modelName": []}]}, "REFUSED: modelName is list"),
    ],
    ids=["null", "object", "list-label"],
)
def test_cli_replay_refuses_a_malformed_candidate_set(
    payload, message, tmp_path, capsys
):
    path = tmp_path / "candidates.json"
    path.write_text(json.dumps(payload))

    assert main(["--replay-stanli", str(path)]) == 1
    assert message in capsys.readouterr().out


def test_cli_replay_refuses_a_file_it_cannot_parse(tmp_path, capsys):
    path = tmp_path / "candidates.json"
    path.write_text('{"candidates": [')

    assert main(["--replay-stanli", str(path)]) == 1
    assert "is not readable JSON" in capsys.readouterr().out


def test_cli_replay_refuses_a_file_too_deep_to_parse(tmp_path, capsys, monkeypatch):
    # How deep json.loads can nest depends on the platform's stack: 100,000
    # levels overflow it on macOS but parse on GitHub's Linux runners. So the
    # parser's RecursionError is simulated here.
    def too_deep(*args, **kwargs):
        raise RecursionError("maximum recursion depth exceeded")

    path = tmp_path / "candidates.json"
    path.write_text('{"candidates": []}')
    monkeypatch.setattr(json, "loads", too_deep)

    assert main(["--replay-stanli", str(path)]) == 1
    assert "is not readable JSON" in capsys.readouterr().out


def test_cli_replay_refuses_a_deeply_nested_file(tmp_path, capsys):
    # Whether or not the platform can parse it, replay refuses the file
    # without a traceback: as unreadable, or for an entry that isn't an object.
    path = tmp_path / "candidates.json"
    path.write_text('{"candidates": ' + "[" * 100000 + "]" * 100000 + "}")

    assert main(["--replay-stanli", str(path)]) == 1
    out = capsys.readouterr().out
    assert out.startswith("REFUSED: ")
    assert (
        "is not readable JSON" in out
        or "a candidate entry is list, not an object" in out
    )


@requires_stanli
def test_cli_replay_refuses_a_repeated_key(tmp_path, capsys):
    # json.loads keeps the last value and another reader may keep the first,
    # so a repeated key could show two readers two records.
    text = json.dumps(replay_record())
    path = tmp_path / "candidate.json"
    path.write_text(text.replace('{"', '{"pointEstimate": 999.0, "', 1))

    assert main(["--replay-stanli", str(path)]) == 1
    assert "repeated key 'pointEstimate'" in capsys.readouterr().out


@requires_stanli
def test_cli_replay_refuses_a_bad_record_and_still_replays_the_next(tmp_path, capsys):
    record = replay_record()
    huge = json.loads(json.dumps(record))
    huge["history"][0]["value"] = 10**400
    tiny = json.loads(json.dumps(record))
    tiny["posteriorPredictive"]["roundIncrement"] = 5e-324
    path = tmp_path / "candidates.json"
    path.write_text(json.dumps({"candidates": [huge, tiny, record]}))

    assert main(["--replay-stanli", str(path)]) == 1
    output = capsys.readouterr().out.splitlines()
    assert "REFUSED: non-finite value" in output[0]
    assert "REFUSED: a value is too large to round" in output[1]
    assert output[2].endswith("replayed exactly")


@requires_stanli
def test_cli_replay_refuses_a_program_whose_fit_fails(tmp_path, capsys):
    source = STAN_PROGRAMS["stanli-ar1-t"]
    data_block = source[: source.index("}") + 1]
    failing = (
        data_block
        + '\nparameters { real mu; }\nmodel { reject("always"); }\n'
        + "generated quantities { real y_next = mu; }\n"
    )
    record = replay_record(CUSTOM_MODEL, STAN_PROGRAMS["stanli-ar1-t"])
    history = normalize_history(record["history"])
    program = {
        "name": CUSTOM_MODEL,
        "sha256": program_sha256(failing),
        "source": failing,
    }
    record["posteriorPredictive"]["program"] = program
    record["candidateId"] = candidate_id(
        record["targetDataPointId"],
        record["targetPeriod"],
        "stanli",
        model_key(CUSTOM_MODEL, failing),
        history,
    )
    record["posteriorPredictive"]["seed"] = stanli_seed(record["candidateId"])
    path = tmp_path / "candidate.json"
    path.write_text(json.dumps(record))

    assert main(["--replay-stanli", str(path)]) == 1
    assert "REFUSED: the fit failed" in capsys.readouterr().out


# b30fab99's builder wrote this record from a custom program whose y_next is
# always 1e14, with a rounding increment of 0.0001. A step of the increment
# can't move an endpoint off 1e14, so that build left every endpoint on the
# point, where this version moves each one to the next float out.
LEGACY_NARROW_CANDIDATE = (
    Path(__file__).parent / "fixtures" / "stanli_b30fab99_narrow_candidate.json"
)


@requires_stanli
def test_cli_replays_an_earlier_narrow_candidate_only_when_asked(capsys):
    path = str(LEGACY_NARROW_CANDIDATE)

    assert main(["--replay-stanli", path]) == 1
    out = capsys.readouterr().out
    assert "MISMATCH in quantiles, interval80, interval90;" in out
    assert "replay it with --legacy-endpoints" in out

    assert main(["--replay-stanli", path, "--legacy-endpoints"]) == 0
    out = capsys.readouterr().out
    assert "replayed exactly with the endpoint rule of builds before" in out


@requires_stanli
def test_legacy_endpoint_replay_matches_a_build_whose_endpoints_move(tmp_path):
    # The two rules agree when an increment step moves every endpoint off the
    # point, so the option replays an ordinary candidate exactly.
    record = replay_record(round_increment=0.1)
    path = tmp_path / "candidate.json"
    path.write_text(json.dumps(record))

    assert main(["--replay-stanli", str(path), "--legacy-endpoints"]) == 0


@requires_stanli
@pytest.mark.parametrize(
    "path, value, field",
    [
        (("calibrationN",), 99, "calibrationN"),
        (("diagnostics",), ["edited"], "diagnostics"),
        # This version's endpoint, which the earlier rule never wrote.
        (("interval80", "lower"), math.nextafter(1e14, -math.inf), "interval80"),
        (("quantiles", "p90"), math.nextafter(1e14, math.inf), "quantiles"),
        (("posteriorPredictive", "draws"), 3999, "posteriorPredictive.draws"),
    ],
)
def test_legacy_endpoint_replay_still_compares_every_field(
    tmp_path, capsys, path, value, field
):
    record = json.loads(LEGACY_NARROW_CANDIDATE.read_text())
    target = record
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    candidate = tmp_path / "candidate.json"
    candidate.write_text(json.dumps(record))

    assert main(["--replay-stanli", str(candidate), "--legacy-endpoints"]) == 1
    assert f"MISMATCH in {field}\n" in capsys.readouterr().out


# b30fab99's builder wrote this record from four prints of 1.0 with an
# increment of 0.0001 and a walk-forward score. The program draws 1e14 for the
# candidate itself and 1.7815e308 at the one walk-forward cutoff, where the
# earlier rule leaves an infinite p95 that the score never uses and this
# version refuses.
LEGACY_SCORED_CANDIDATE = (
    Path(__file__).parent / "fixtures" / "stanli_b30fab99_scored_candidate.json"
)


@requires_stanli
def test_cli_replays_an_earlier_scored_candidate_only_when_asked(tmp_path, capsys):
    path = str(LEGACY_SCORED_CANDIDATE)

    assert main(["--replay-stanli", path]) == 1
    out = capsys.readouterr().out
    assert "REFUSED: an interval endpoint is not finite;" in out
    assert "replay it with --legacy-endpoints" in out

    assert main(["--replay-stanli", path, "--legacy-endpoints"]) == 0
    assert "replayed exactly" in capsys.readouterr().out

    record = json.loads(LEGACY_SCORED_CANDIDATE.read_text())
    record["backtestScore"]["interval80Coverage"] = 1.0
    edited = tmp_path / "candidate.json"
    edited.write_text(json.dumps(record))

    assert main(["--replay-stanli", str(edited), "--legacy-endpoints"]) == 1
    assert "MISMATCH in backtestScore\n" in capsys.readouterr().out


# b30fab99's builder wrote this record like the scored one, but unrounded and
# with a point of 5.0, so its own endpoints sit off the point and only its
# walk-forward fit had the infinite p95.
LEGACY_OFFPOINT_CANDIDATE = (
    Path(__file__).parent / "fixtures" / "stanli_b30fab99_offpoint_candidate.json"
)


@requires_stanli
def test_cli_names_the_legacy_option_for_a_non_finite_walk_forward_endpoint(capsys):
    path = str(LEGACY_OFFPOINT_CANDIDATE)

    assert main(["--replay-stanli", path]) == 1
    out = capsys.readouterr().out
    assert "REFUSED: an interval endpoint is not finite; only builds before" in out
    assert "replay it with --legacy-endpoints" in out

    assert main(["--replay-stanli", path, "--legacy-endpoints"]) == 0
    assert "replayed exactly" in capsys.readouterr().out


@requires_stanli
def test_cli_names_the_legacy_option_only_where_it_can_help(tmp_path, capsys):
    # The option changes only the endpoint rule, so a seed that doesn't follow
    # from the id is refused without naming it, endpoint on the point or not.
    record = json.loads(LEGACY_NARROW_CANDIDATE.read_text())
    record["posteriorPredictive"]["seed"] += 1
    path = tmp_path / "candidate.json"
    path.write_text(json.dumps(record))

    assert main(["--replay-stanli", str(path)]) == 1
    out = capsys.readouterr().out
    assert "REFUSED: seed does not follow from the candidate id\n" in out
    assert "--legacy-endpoints" not in out


@pytest.mark.parametrize(
    "record, touches",
    [
        ({"pointEstimate": 1.0, "interval80": {"lower": 1.0, "upper": 2.0}}, True),
        ({"pointEstimate": 1.0, "interval90": {"lower": 0.0, "upper": 1.0}}, True),
        (
            {
                "pointEstimate": 1.0,
                "interval80": {"lower": 0.5, "upper": 2.0},
                "interval90": {"lower": 0.0, "upper": 3.0},
            },
            False,
        ),
        ({"pointEstimate": 1, "interval80": {"lower": 1, "upper": 2}}, False),
        ({"pointEstimate": 1.0, "interval80": [1.0, 2.0]}, False),
        ({}, False),
    ],
)
def test_interval_touches_point_reads_only_float_endpoints(record, touches):
    assert stan_candidates.interval_touches_point(record) is touches


@requires_stanli
def test_the_module_entry_point_builds_a_stanli_candidate():
    # Run as a module, timeseries.py loads as __main__, a second copy whose
    # observation class the stanli builder doesn't take.
    history = [
        {"period": f"2026-0{month}", "value": float(month)} for month in (1, 2, 3)
    ]
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "brier.timeseries",
            "--target-id",
            "test.series",
            "--target-period",
            "2026-04",
            "--history-json",
            json.dumps(history),
            "--models",
            "stanli-rw-drift-t",
            "--generated-at",
            GENERATED_AT,
        ],
        capture_output=True,
        text=True,
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    candidates = json.loads(completed.stdout)["candidates"]
    assert [candidate["library"] for candidate in candidates] == ["stanli"]


@requires_stanli
def test_cli_replay_flags_a_top_level_key_spelled_like_a_nested_one(tmp_path, capsys):
    record = replay_record()
    record["posteriorPredictive.seed"] = "bogus seed"
    path = tmp_path / "candidate.json"
    path.write_text(json.dumps(record))

    assert main(["--replay-stanli", str(path)]) == 1
    assert 'MISMATCH in "posteriorPredictive.seed"' in capsys.readouterr().out


@requires_stanli
def test_cli_replays_a_candidate_set_and_flags_a_changed_record(tmp_path, capsys):
    candidate_set = build_candidate_set(
        target_data_point_id="test.series",
        target_period="next",
        history=rounded_walk(30),
        models=["persistence", "stanli-rw-drift-t", "stanli-ar1-t"],
        generated_at=GENERATED_AT,
    )
    path = tmp_path / "candidates.json"
    path.write_text(json.dumps(candidate_set))

    assert main(["--replay-stanli", str(path)]) == 0
    assert capsys.readouterr().out.count("replayed exactly") == 2

    candidate_set["candidates"][1]["posteriorPredictive"]["seed"] += 1
    candidate_set["candidates"][2]["pointEstimate"] += 1
    path.write_text(json.dumps(candidate_set))

    assert main([f"--replay-stanli={path}"]) == 1
    out = capsys.readouterr().out
    assert "REFUSED: seed does not follow from the candidate id" in out
    assert "MISMATCH in pointEstimate" in out

    del candidate_set["candidates"][2]["posteriorPredictive"]["roundIncrement"]
    path.write_text(json.dumps(candidate_set))

    assert main(["--replay-stanli", str(path)]) == 1
    assert "REFUSED: missing field 'roundIncrement'" in capsys.readouterr().out


@requires_stanli
def test_cli_replay_refuses_a_swapped_program_and_flags_an_edited_score(
    tmp_path, capsys
):
    # The two edits round 1 of the review made: another program under a
    # built-in's name, and a zeroed walk-forward error with a shorter sampler.
    candidate_set = build_candidate_set(
        target_data_point_id="test.series",
        target_period="next",
        history=rounded_walk(9),
        models=["stanli-rw-drift-t", "stanli-ar1-t", "stanli-ar1-diff-t"],
        generated_at=GENERATED_AT,
    )
    swap_in_another_program(candidate_set["candidates"][0])
    candidate_set["candidates"][1]["backtestScore"]["meanAbsoluteError"] = 0.0
    shorten_the_sampler(candidate_set["candidates"][2])
    path = tmp_path / "candidates.json"
    path.write_text(json.dumps(candidate_set))

    assert main(["--replay-stanli", str(path)]) == 1
    out = capsys.readouterr().out
    assert "REFUSED: recorded source is not this version's built-in" in out
    assert "MISMATCH in backtestScore" in out
    assert "REFUSED: recorded sampler settings" in out
    assert "replayed exactly" not in out


@requires_stanli
def test_cli_replay_refuses_malformed_and_mislabeled_records(tmp_path, capsys):
    candidate_set = build_candidate_set(
        target_data_point_id="test.series",
        target_period="next",
        history=rounded_walk(30),
        models=["persistence", "stanli-rw-drift-t", "stanli-ar1-t"],
        generated_at=GENERATED_AT,
    )
    genuine = candidate_set["candidates"][1]
    # A copy under the same id that a near-miss label once kept out of replay.
    forged = json.loads(json.dumps(genuine))
    forged["library"] = "stanli "
    forged["pointEstimate"] = 78.6
    candidate_set["candidates"][2]["posteriorPredictive"]["quantiles"][0] = 0.05
    candidate_set["candidates"].append(forged)
    path = tmp_path / "candidates.json"
    path.write_text(json.dumps(candidate_set))

    assert main(["--replay-stanli", str(path)]) == 1
    out = capsys.readouterr().out
    assert "REFUSED: library is 'stanli ', not 'stanli'" in out
    assert "REFUSED: malformed record" in out
    assert "skipped 1 candidates from other libraries" in out
    assert out.count("replayed exactly") == 1

    genuine["posteriorPredictive"]["roundIncrement"] = "0.1"
    path.write_text(json.dumps({"candidates": [genuine, 7]}))

    assert main(["--replay-stanli", str(path)]) == 1
    out = capsys.readouterr().out
    assert "REFUSED: a candidate entry is int, not an object" in out
    assert "REFUSED: malformed record" in out


@requires_stanli
def test_a_non_finite_r_hat_on_a_varying_parameter_fails_the_fit(monkeypatch):
    import stanli

    original = stanli.Fit.summary

    def nan_r_hats(self, params=None):
        summary = original(self, params)
        summary.r_hat[:] = math.nan
        return summary

    monkeypatch.setattr(stanli.Fit, "summary", nan_r_hats)
    candidate = build(backtest=False)
    sampler = candidate.posterior_predictive["sampler"]

    # delta, sigma, nu and tau vary; y_next and the sampler's columns drop out.
    assert sampler["nonFiniteRhat"] == 4
    assert sampler["maxRhat"] is None
    assert stan_candidates.sampler_failed(sampler)
    assert stan_candidates.SAMPLER_WARNING in candidate.diagnostics


CONSTANT_TRANSFORMED = (
    stan_candidates._DATA_BLOCK
    + """
parameters {
  real mu;
}
transformed parameters {
  real fixed = y_loc;
}
model {
  mu ~ normal(0, 1);
}
generated quantities {
  real y_next = y_loc + y_scale * (mu + normal_rng(0, 1));
}
"""
)


@requires_stanli
def test_a_constant_transformed_parameter_does_not_fail_the_fit():
    candidate = build(CUSTOM_MODEL, program=CONSTANT_TRANSFORMED, backtest=False)
    sampler = candidate.posterior_predictive["sampler"]

    assert sampler["nonFiniteRhat"] == 0
    assert sampler["maxRhat"] <= stan_candidates.MAX_RHAT
    assert not any(line.startswith("WARNING") for line in candidate.diagnostics)


DISCRETE_NEXT = (
    stan_candidates._DATA_BLOCK
    + CUSTOM_PARAMETERS
    + "generated quantities { real y_next = y_loc + poisson_rng(1); }"
)


@requires_stanli
def test_tied_quantiles_carry_a_warning():
    candidate = build(CUSTOM_MODEL, program=DISCRETE_NEXT, backtest=False)
    values = predictive_quantiles(candidate)

    assert any(upper <= lower for lower, upper in zip(values, values[1:]))
    assert stan_candidates.TIE_WARNING in candidate.diagnostics


@requires_stanli
def test_walk_forward_seeds_differ_between_targets():
    history = normalize_history(rounded_walk(30))

    def score(target):
        return backtest_stanli(
            "stanli-rw-drift-t", history, max_rows=3, target_data_point_id=target
        )

    assert score("a") == score("a")
    assert score("a") != score("b")


def test_cli_replay_says_when_a_file_holds_no_stanli_candidate(tmp_path, capsys):
    path = tmp_path / "candidates.json"
    path.write_text(json.dumps({"candidates": [{"library": "statsmodels"}]}))

    assert main(["--replay-stanli", str(path)]) == 1
    assert "no stanli candidates" in capsys.readouterr().out
