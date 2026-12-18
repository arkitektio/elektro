"""Fit helpers: the spike-phase rate and the bounds transforms."""

import numpy as np
import pytest

pytest.importorskip("jaxley")

import jax  # noqa: E402
import jax.numpy as jnp  # noqa: E402

from elektro.fitting import Evaluation  # noqa: E402
from elektro.jaxley import (  # noqa: E402
    Trainable,
    compare,
    minimize,
    normalized_mse,
    phase_rate,
    to_unconstrained,
    to_values,
)

jax.config.update("jax_enable_x64", True)
DT = 0.05


def _train(period: float, phase: float = 0.0) -> jax.Array:
    """A spike-like wave crossing 0 mV upward once per period."""
    t = jnp.arange(int(1000 / DT) + 1) * DT
    return 40.0 * jnp.sin(2 * jnp.pi * (t - phase) / period) - 5.0


def test_phase_rate_is_the_rate_and_continuous() -> None:
    assert float(phase_rate(_train(40.0), DT, 200.0, 800.0)) == pytest.approx(
        25.0, rel=1e-3
    )
    # A crossing sliding over a window edge changes nothing.
    rates = [
        float(phase_rate(_train(40.0, p), DT, 200.0, 800.0))
        for p in np.linspace(0, 40, 17)
    ]
    assert np.ptp(rates) < 0.05


def test_phase_rate_has_a_gradient() -> None:
    grad = jax.grad(lambda p: phase_rate(_train(p), DT, 200.0, 800.0))(40.0)
    assert float(grad) == pytest.approx(-1000.0 / 40.0**2, rel=0.05)


def test_bounds_roundtrip() -> None:
    ts = [
        Trainable("g", ("model", "X"), "S/cm2", 0.01, 1.0, True, 0.12, "g", 0, (1.0,)),
        Trainable(
            "e", ("model", "Y"), "mV", -80.0, -60.0, False, -65.0, "e", 1, (1.0,)
        ),
    ]
    values = jnp.asarray([0.12, -65.0])
    assert np.allclose(to_values(to_unconstrained(values, ts), ts), values)


def _pair() -> list[Trainable]:
    return [
        Trainable("a", ("model", "X"), "mV", 0.0, 10.0, False, 2.0, "a", 0, (1.0,)),
        Trainable("b", ("model", "Y"), "S/cm2", 0.1, 10.0, True, 1.0, "b", 1, (1.0,)),
    ]


def test_minimize_pairs_each_loss_with_the_values_that_gave_it() -> None:
    target = jnp.asarray([8.0, 12.0])  # 6 and 2, or 2 and 6

    def predict(values: jax.Array) -> tuple[jax.Array, jax.Array]:
        f = lambda v: jnp.stack([v[0] + v[1], v[0] * v[1]])  # noqa: E731
        return f(values), jax.jacfwd(f)(values)

    steps = minimize(compare(predict, target), _pair(), 200)
    assert len(steps) == 201
    assert steps[0].values == pytest.approx((2.0, 1.0))
    assert steps[-1].loss < 1e-3 * steps[0].loss
    for step in steps[::50]:
        a, b = step.values
        assert step.predictions == pytest.approx((a + b, a * b))
        assert step.loss == pytest.approx(
            float(normalized_mse(jnp.asarray(step.predictions), target))
        )


def test_minimize_takes_any_objective() -> None:
    """A loss of several terms, negative, with nothing predicted per step."""

    def objective(values: jax.Array) -> Evaluation:
        near, small = (values[0] - 5.0) ** 2, values[1]
        return Evaluation(
            near + small - 100.0,
            jnp.asarray([2 * (values[0] - 5.0), 1.0]),
            terms={"near": near, "small": small},
        )

    steps = minimize(objective, _pair(), 50)
    assert steps[-1].loss < steps[0].loss < 0
    assert steps[0].terms == pytest.approx({"near": 9.0, "small": 1.0})


def test_linear_bounds_through_zero_have_a_gradient() -> None:
    ts = [
        Trainable("e", ("model", "X"), "mV", -80.0, 20.0, False, -30.0, "e", 0, (1.0,)),
        Trainable("g", ("model", "Y"), "nS", 0.0, 4.0, False, 2.0, "g", 1, (1.0,)),
    ]
    u = to_unconstrained(jnp.asarray([-30.0, 2.0]), ts)
    grad = jax.grad(lambda u: to_values(u, ts).sum())(u)
    assert np.allclose(grad, [25.0, 1.0])  # a quarter of the range, mid-range
