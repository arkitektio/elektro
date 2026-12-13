"""Fitting a model's trainable parameters: bounded transforms, a differentiable rate, the fitted config.

A trainable parameter (``trainable`` + ``bounds`` on a compartment's section param) is one
scalar shared by every branch of its compartment, optimized unconstrained: ``u`` maps into
the bounds through a sigmoid, in log space for LOG bounds.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from kanne.scalars import GenericQuantity

from elektro.api.schema import ModelConfigInput, NeuronModel

from .build import JaxleyCell, _value, _value_of

if TYPE_CHECKING:
    import jax


@dataclass(frozen=True)
class Trainable:
    """One fitted value: a compartment's mechanism parameter, in the definition's unit."""

    compartment: str
    mechanism: str
    param: str
    unit: str
    lower: float
    upper: float
    log: bool
    initial: float
    branches: tuple[int, ...]

    @property
    def name(self) -> str:
        return f"{self.compartment} {self.mechanism}.{self.param}"


def trainables(model: NeuronModel, built: JaxleyCell) -> list[Trainable]:
    """The model's trainable parameters, made trainable on ``built`` in this order."""
    from elektro_mechanisms import UNITS

    out: list[Trainable] = []
    for comp in model.config.cells[0].biophysics.compartments:
        for sp in comp.section_params:
            if not sp.trainable:
                continue
            assert sp.bounds is not None
            p = next(
                p
                for p in built.definitions[sp.mechanism].parameters
                if p.name == sp.param
            )
            unit = UNITS[p.dimension]
            branches = tuple(built.branches(comp.id))
            if not branches:
                continue
            t = Trainable(
                compartment=comp.id,
                mechanism=sp.mechanism,
                param=sp.param,
                unit=unit,
                lower=_value_of(sp.bounds.lower, unit),
                upper=_value_of(sp.bounds.upper, unit),
                log=str(sp.bounds.transform).endswith("LOG"),
                initial=_value(
                    sp.distribution, unit, f"{comp.id} {sp.mechanism}.{sp.param}"
                ),
                branches=branches,
            )
            built.cell.branch(list(branches)).make_trainable(
                f"{sp.mechanism}_{sp.param}", verbose=False
            )
            out.append(t)
    return out


def to_values(u: "jax.Array", ts: list[Trainable]) -> "jax.Array":
    """Unconstrained ``u`` (one per trainable) → values inside the bounds."""
    import jax.numpy as jnp
    from jax.nn import sigmoid

    lo = jnp.asarray([t.lower for t in ts])
    hi = jnp.asarray([t.upper for t in ts])
    log = jnp.asarray([t.log for t in ts])
    s = sigmoid(u)
    return jnp.where(log, lo * (hi / lo) ** s, lo + (hi - lo) * s)


def to_unconstrained(values: "jax.Array", ts: list[Trainable]) -> "jax.Array":
    """The inverse of :func:`to_values`."""
    import jax.numpy as jnp

    lo = jnp.asarray([t.lower for t in ts])
    hi = jnp.asarray([t.upper for t in ts])
    log = jnp.asarray([t.log for t in ts])
    s = jnp.where(
        log, jnp.log(values / lo) / jnp.log(hi / lo), (values - lo) / (hi - lo)
    )
    s = jnp.clip(s, 1e-6, 1 - 1e-6)
    return jnp.log(s / (1 - s))


def to_params(values: "jax.Array", ts: list[Trainable]) -> list[dict[str, "jax.Array"]]:
    """Jaxley ``params`` for ``integrate``: each value on every branch of its compartment."""
    import jax.numpy as jnp

    return [
        {f"{t.mechanism}_{t.param}": jnp.full(len(t.branches), values[i])}
        for i, t in enumerate(ts)
    ]


def phase_rate(
    v: "jax.Array",
    dt: float,
    start: float,
    stop: float,
    threshold: float = 0.0,
    max_spikes: int = 512,
) -> "jax.Array":
    """Firing rate (Hz) over [start, stop) ms as the spike phase it advances.

    The phase at T is k + (T - t_k) / (t_k+1 - t_k) between interpolated crossings t_k and t_k+1
    (extrapolated from the first or last pair outside them). It is continuous as a spike crosses
    T, so the rate has a true gradient wherever the spike count is fixed, and counts doublets as
    a count would. Simulate one ISI past ``stop``. 0 below two spikes.
    """
    import jax
    import jax.numpy as jnp

    t = jnp.arange(v.shape[-1] - 1) * dt
    up = jax.lax.stop_gradient((v[:-1] < threshold) & (v[1:] >= threshold))
    step = jnp.where(up, v[1:] - v[:-1], 1.0)
    tc = t + dt * jnp.where(up, (threshold - v[:-1]) / step, 0.0)
    (idx,) = jnp.nonzero(up, size=max_spikes, fill_value=0)
    n = up.sum()
    ts = tc[idx]
    order = jax.lax.stop_gradient(jnp.where(jnp.arange(max_spikes) < n, ts, jnp.inf))

    def phase(at: float) -> "jax.Array":
        lo = jnp.clip((order <= at).sum() - 1, 0, jnp.maximum(n - 2, 0))
        span = jnp.where(n >= 2, ts[lo + 1] - ts[lo], 1.0)
        return lo + (at - ts[lo]) / span

    return jnp.where(
        n >= 2, 1000.0 * (phase(stop) - phase(start)) / (stop - start), 0.0
    )


def fitted_config(
    model: NeuronModel, values: dict[str, float], ts: list[Trainable]
) -> ModelConfigInput:
    """The model's config with each trainable at its fitted value (still trainable, same bounds)."""
    config = model.config.as_input()
    fitted = {(t.compartment, t.mechanism, t.param): t for t in ts}
    for cell in config.cells or []:
        for comp in cell.biophysics.compartments or []:
            for sp in comp.section_params or []:
                t = fitted.get((comp.id, sp.mechanism, sp.param))
                if t is not None:
                    unit = GenericQuantity._normalize_string(t.unit)
                    sp.distribution.value = GenericQuantity.validate(
                        f"{values[t.name]!r} {unit}"
                    )
    return config
