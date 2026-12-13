"""Fit helpers: the spike-phase rate and the bounds transforms."""

import numpy as np
import pytest

pytest.importorskip("jaxley")

import jax  # noqa: E402
import jax.numpy as jnp  # noqa: E402

from elektro.jaxley import Trainable, phase_rate, to_unconstrained, to_values  # noqa: E402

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
