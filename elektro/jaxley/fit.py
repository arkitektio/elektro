"""Fitting a model's values: bounded transforms, a differentiable rate, the fitted config.

A fit spec frees values of a model, each within bounds: a compartment's mechanism parameter
(a linear one: either end), a model-wide mechanism parameter, a section's length, diameter, ra
or cm (build with the spec, so a length or diameter keeps the segment count of its finest
bound), the model's ra, cm, temperature or v_init, or a fixed ion value. Each is one scalar,
optimized unconstrained: ``u`` maps into the bounds through a sigmoid, in log space for LOG
bounds. Run values through `integrate`, which starts the channels at their steady state.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, cast

from kanne.scalars import GenericQuantity

from elektro.api.schema import (
    FitTargetKind,
    IonField,
    LinearEnd,
    ModelConfigInput,
    ModelField,
    NeuronModel,
    SectionField,
)
from elektro.fitting import Evaluation, FitStep

from .build import FreeValueLike, JaxleyCell, _Bounds, _length_um, _value_of

if TYPE_CHECKING:
    import jax
    import optax
    from jaxley.modules.base import Module


class _Quantity(Protocol):
    def to(self, unit: str) -> Any: ...  # noqa: ANN401


@dataclass(frozen=True)
class Trainable:
    """One fitted value, in ``unit``: where it lives in the config, and what it sets in Jaxley.

    ``target`` is the config value, which `fitted_config` writes back:
    ``("param", compartment, mechanism, param, "value"|"proximal"|"distal")``,
    ``("mechanism", mechanism, param)``, ``("section", section, field)``, ``("model", field)``
    or ``("ion", compartment or "", ion, field)``. It sets the Jaxley value ``key`` to
    ``value * scale[k] + offset[k]`` on entry k of Jaxley parameter ``group``; trainables sharing a
    group add (``offset`` holds the fixed end of a linear parameter freed at one end).
    """

    name: str
    target: tuple[str, ...]
    unit: str
    lower: float
    upper: float
    log: bool
    initial: float
    key: str
    group: int
    scale: tuple[float, ...]
    offset: tuple[float, ...] = ()


_SECTION = {  # field: (Jaxley key, unit, factor)
    SectionField.LENGTH: ("length", "um", None),
    SectionField.DIAM: ("radius", "um", 0.5),
    SectionField.RA: ("axial_resistivity", "ohm*cm", 1.0),
    SectionField.CM: ("capacitance", "microfarad/cm**2", 1.0),
}
_MODEL = {  # field: (Jaxley key, unit)
    ModelField.RA: ("axial_resistivity", "ohm*cm"),
    ModelField.CM: ("capacitance", "microfarad/cm**2"),
    ModelField.TEMPERATURE: ("celsius", "degC"),
    ModelField.V_INIT: ("v", "millivolt"),
}
_ION = {  # field: (attribute, Jaxley key pattern, unit)
    IonField.REVERSAL_POTENTIAL: ("reversal_potential", "e{}", "millivolt"),
    IonField.INTERNAL_CONCENTRATION: ("internal_concentration", "{}i", "millimolar"),
    IonField.EXTERNAL_CONCENTRATION: ("external_concentration", "{}o", "millimolar"),
}


def _in(q: _Quantity | None, unit: str) -> float:
    assert q is not None
    return float(q.to(unit).magnitude)


def trainables(
    model: NeuronModel, free: Sequence[FreeValueLike], built: JaxleyCell
) -> list[Trainable]:
    """A fit spec's free values, made trainable on ``built``, in the spec's order.

    Where values overlap the more specific one wins, as the build sets them: a compartment's
    parameter over a model-wide one, a section's ra/cm over the model's, a compartment's ion
    over the model's. A Jaxley value is never trained twice; the two ends of a linear
    parameter share one, and an end left out stays at the model's value.
    """
    from elektro_mechanisms import UNITS

    config = model.config
    (cell,) = config.cells
    nodes = built.cell.nodes
    every = list(range(len(built.categories)))
    claimed: set[tuple[str, int]] = set()
    groups: list[str] = []
    linear: dict[
        tuple[str, str, str], int
    ] = {}  # (compartment, mechanism, param) -> group
    out: list[Trainable] = []

    def group(key: str, branches: list[int], per_comp: bool = False) -> int:
        if not branches:
            raise ValueError(f"Free value {key!r} sets nothing in this cell.")
        for b in branches:
            if (key, b) in claimed:
                raise ValueError(f"{key!r} on branch {b} is freed twice.")
            claimed.add((key, b))
        view = built.cell.branch(branches)
        (view.comp("all") if per_comp else view).make_trainable(key, verbose=False)
        groups.append(key)
        return len(groups) - 1

    def add(
        name: str,
        target: tuple[str, ...],
        unit: str,
        bounds: _Bounds,
        initial: float,
        key: str,
        g: int,
        scale: list[float],
        offset: list[float] | None = None,
    ) -> None:
        out.append(
            Trainable(
                name=name,
                target=target,
                unit=unit,
                lower=_value_of(bounds.lower, unit),
                upper=_value_of(bounds.upper, unit),
                log=bounds.transform is None
                or str(bounds.transform).endswith("LOG"),  # LOG is the default
                initial=initial,
                key=key,
                group=g,
                scale=tuple(scale),
                offset=tuple(offset or ()),
            )
        )

    def unit_of(mechanism: str, param: str) -> str:
        p = next(p for p in built.definitions[mechanism].parameters if p.name == param)
        return UNITS[p.dimension]

    def owner(b: int) -> str:
        return next(p.section for p in built.parts if built.index[p.id][0] == b)

    def ion_branches(key: str, branches: list[int]) -> list[int]:
        """The branches that hold ``key`` (a mechanism there reads it)."""
        if key not in nodes.columns:
            return []
        held = set(nodes.loc[nodes[key].notna(), "global_branch_index"])
        return [b for b in branches if b in held]

    if cell.id is not None and any(f.cell not in (None, cell.id) for f in free):
        raise ValueError(f"Jaxley fits the model's one cell, {cell.id!r}.")
    compartments = {c.id: c for c in cell.biophysics.compartments}
    sections = {s.id: s for s in cell.topology.sections}
    K = FitTargetKind
    for f in free:
        kind = FitTargetKind(f.kind)
        if kind == K.SECTION_PARAM:
            assert f.compartment and f.mechanism and f.param
            comp = compartments[f.compartment]
            sp = next(
                p
                for p in comp.section_params
                if (p.mechanism, p.param) == (f.mechanism, f.param)
            )
            unit, key = unit_of(f.mechanism, f.param), f"{f.mechanism}_{f.param}"
            branches = built.branches(comp.id)
            name = f"{comp.id} {f.mechanism}.{f.param}"
            dist = sp.distribution
            if f.end is None:
                assert dist.value is not None
                add(
                    name,
                    ("param", comp.id, f.mechanism, f.param, "value"),
                    unit,
                    f.bounds,
                    _value_of(dist.value, unit),
                    key,
                    group(key, branches),
                    [1.0] * len(branches),
                )
                continue
            assert dist.proximal_value is not None and dist.distal_value is not None
            fr = built.fractions(branches)
            ends = {
                LinearEnd.PROXIMAL: (
                    _value_of(dist.proximal_value, unit),
                    [1 - x for x in fr],
                ),
                LinearEnd.DISTAL: (_value_of(dist.distal_value, unit), fr),
            }
            end = LinearEnd(f.end)
            other = (
                LinearEnd.DISTAL if end == LinearEnd.PROXIMAL else LinearEnd.PROXIMAL
            )
            here = (comp.id, f.mechanism, f.param)
            freed_too = any(
                FitTargetKind(o.kind) == K.SECTION_PARAM
                and (o.compartment, o.mechanism, o.param) == here
                and o.end is not None
                and LinearEnd(o.end) == other
                for o in free
            )
            if here not in linear:
                linear[here] = group(key, branches, per_comp=True)
            value, scale = ends[end]
            fixed, fixed_scale = ends[other]
            add(
                f"{name} {end.value.lower()}",
                ("param", comp.id, f.mechanism, f.param, end.value.lower()),
                unit,
                f.bounds,
                value,
                key,
                linear[here],
                scale,
                None if freed_too else [fixed * x for x in fixed_scale],
            )
        elif kind == K.MECHANISM_PARAM:
            assert f.mechanism and f.param
            mp = next(
                p
                for p in config.mechanism_params
                if (p.mechanism, p.param) == (f.mechanism, f.param)
            )
            unit, key = unit_of(f.mechanism, f.param), f"{f.mechanism}_{f.param}"
            branches = sorted(
                b
                for c in cell.biophysics.compartments
                if f.mechanism in c.mechanisms
                and not any(
                    (p.mechanism, p.param) == (f.mechanism, f.param)
                    for p in c.section_params
                )
                for b in built.branches(c.id)
            )
            add(
                f"{f.mechanism}.{f.param}",
                ("mechanism", f.mechanism, f.param),
                unit,
                f.bounds,
                _value_of(mp.value, unit),
                key,
                group(key, branches),
                [1.0] * len(branches),
            )
        elif kind == K.SECTION:
            assert f.section and f.section_field
            sec = sections[f.section]
            field = SectionField(f.section_field)
            key, unit, factor = _SECTION[field]
            if field == SectionField.LENGTH:
                initial = _length_um(sec)
            elif field == SectionField.DIAM:
                initial = _in(sec.diam, "micrometer")
            elif field == SectionField.RA:
                initial = _in(sec.ra, "ohm*cm")
            else:
                initial = _in(sec.cm, "microfarad/cm**2")
            branches = built.section_branches(sec.id)
            on = {built.index[p.id][0]: p for p in built.parts if p.section == sec.id}
            # Jaxley's length is per compartment; a piece holds (x1 - x0) of the section.
            scale = [
                (on[b].x1 - on[b].x0) / on[b].nseg if factor is None else factor
                for b in branches
            ]
            add(
                f"{sec.id} {field.value.lower()}",
                ("section", sec.id, field.value),
                unit,
                f.bounds,
                initial,
                key,
                group(key, branches),
                scale,
            )
        elif kind == K.MODEL:
            assert f.model_field
            field = ModelField(f.model_field)
            key, unit = _MODEL[field]
            initial = _in(
                {
                    ModelField.RA: config.ra,
                    ModelField.CM: config.cm,
                    ModelField.TEMPERATURE: config.temperature,
                    ModelField.V_INIT: config.v_init,
                }[field],
                unit,
            )
            branches = every
            if field in (ModelField.RA, ModelField.CM):  # a section's own value wins
                attr = field.value.lower()
                branches = [
                    b for b in every if getattr(sections[owner(b)], attr) is None
                ]
            add(
                f"model {field.value.lower()}",
                ("model", field.value),
                unit,
                f.bounds,
                initial,
                key,
                group(key, branches),
                [1.0] * len(branches),
            )
        else:
            assert f.ion and f.ion_field
            field = IonField(f.ion_field)
            attr, pattern, unit = _ION[field]
            key = pattern.format(f.ion)
            if f.compartment is not None:
                comp = compartments[f.compartment]
                setting = next(i for i in comp.ions if i.ion == f.ion)
                mine = built.branches(comp.id)
                where = comp.id
            else:
                setting = next(i for i in config.ions if i.ion == f.ion)
                mine = [  # where no compartment sets this value itself
                    b
                    for c in cell.biophysics.compartments
                    if not any(
                        i.ion == f.ion and getattr(i, attr) is not None for i in c.ions
                    )
                    for b in built.branches(c.id)
                ]
                where = "model"
            branches = ion_branches(key, sorted(mine))
            add(
                f"{where} {f.ion} {attr}",
                (
                    "ion",
                    "" if f.compartment is None else f.compartment,
                    f.ion,
                    field.value,
                ),
                unit,
                f.bounds,
                _in(getattr(setting, attr), unit),
                key,
                group(key, branches),
                [1.0] * len(branches),
            )
    return out


def to_values(u: "jax.Array", ts: list[Trainable]) -> "jax.Array":
    """Unconstrained ``u`` (one per trainable) → values inside the bounds."""
    import jax.numpy as jnp
    from jax.nn import sigmoid

    lo = jnp.asarray([t.lower for t in ts])
    hi = jnp.asarray([t.upper for t in ts])
    log = jnp.asarray([t.log for t in ts])
    # The log branch is differentiated for linear bounds too: give it a ratio it can take (theirs
    # may be infinite or negative), or their gradient is NaN.
    ratio = jnp.where(log, hi, 1.0) / jnp.where(log, lo, 1.0)
    s = sigmoid(u)
    return jnp.where(log, lo * ratio**s, lo + (hi - lo) * s)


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


def normalized_mse(prediction: "jax.Array", target: "jax.Array") -> "jax.Array":
    """The mean squared error over the target's mean square: 1 is as bad as predicting 0."""
    import jax.numpy as jnp

    return jnp.mean((prediction - target) ** 2) / jnp.mean(target**2)


def compare(
    predict: "Callable[[jax.Array], tuple[jax.Array, jax.Array]]",
    target: "jax.Array",
    loss: "Callable[[jax.Array, jax.Array], jax.Array]" = normalized_mse,
) -> "Callable[[jax.Array], Evaluation]":
    """An objective for `minimize`: ``loss(prediction, target)``, one number per target row.

    ``predict`` maps the values to the predictions and their Jacobian, (rows, values). For a
    prediction that should not be kept per step (a trace), write the objective itself.
    """
    import jax

    def objective(values: "jax.Array") -> Evaluation:
        prediction, jac = predict(values)
        value, slope = jax.value_and_grad(loss)(prediction, target)
        return Evaluation(value, slope @ jac, prediction)

    return objective


def minimize(
    objective: "Callable[[jax.Array], Evaluation]",
    ts: list[Trainable],
    steps: int,
    optimizer: "optax.GradientTransformation | None" = None,
    on_step: Callable[[int, FitStep], None] | None = None,
) -> list[FitStep]:
    """Follow the objective's gradient from the model's values, inside the bounds.

    ``objective`` gets the values in the trainables' units. Returns ``steps + 1`` steps: the
    start, then the values after each update, so the last is the fitted model. ``optimizer``
    (Adam at 0.1 by default) steps in the unconstrained values, see `to_values`.
    """
    import jax
    import jax.numpy as jnp
    import numpy as np
    import optax

    def evaluate(u: "jax.Array") -> "tuple[FitStep, jax.Array]":
        values, back = jax.vjp(lambda u: to_values(u, ts), u)
        e = objective(values)
        step = FitStep(
            loss=float(e.loss),
            values=tuple(np.asarray(values).tolist()),
            predictions=tuple(np.asarray(e.predictions).tolist()),
            terms={k: float(v) for k, v in e.terms.items()},
        )
        return step, back(jnp.asarray(e.gradient, values.dtype))[0]

    optimizer = optimizer or optax.adam(0.1)
    u = to_unconstrained(jnp.asarray([t.initial for t in ts]), ts)
    state = optimizer.init(u)
    history: list[FitStep] = []
    for k in range(steps + 1):
        step, gradient = evaluate(u)
        history.append(step)
        if on_step:
            on_step(k, step)
        if k < steps:
            updates, state = optimizer.update(gradient, state)
            u = cast("jax.Array", optax.apply_updates(u, updates))
    return history


def to_params(values: "jax.Array", ts: list[Trainable]) -> list[dict[str, "jax.Array"]]:
    """Jaxley ``params`` for ``integrate``: per group, the sum of its trainables' scaled values."""
    import jax.numpy as jnp

    sums: dict[int, Any] = {}
    keys: dict[int, str] = {}
    for i, t in enumerate(ts):
        term = values[i] * jnp.asarray(t.scale)
        if t.offset:
            term = term + jnp.asarray(t.offset)
        sums[t.group] = term if t.group not in sums else sums[t.group] + term
        keys[t.group] = t.key
    return [{keys[g]: sums[g]} for g in sorted(sums)]


def initial_states(
    cell: "Module", params: list[dict[str, Any]], delta_t: float
) -> dict[str, Any]:
    """The cell's states at the start, with ``params`` applied: as ``init_states``, but traced.

    Jaxley's own initialisation runs at build time, on the built values; a trained value that
    moves a steady state (v_init, temperature, a half-activation) must move it here, as NEURON's
    finitialize does.
    """
    from jaxley.utils.cell_utils import (
        params_to_pstate,
        query_channel_states_and_params,
    )

    # An earlier trace left its own arrays on the cell; jx.integrate refreshes them, but only later.
    cell.to_jax()
    pstate = params_to_pstate(params, cell.indices_set_by_trainables)
    all_params = cell.get_all_parameters(pstate)
    built = cell.get_all_states(pstate)
    states = dict(built)
    nodes = cell.nodes
    assert nodes is not None
    for channel in cell.channels + cell.pumps:
        idx = nodes.index[nodes[channel._name]].to_numpy()
        init = channel.init_state(
            query_channel_states_and_params(
                built, list(channel.channel_states or {}), idx
            ),
            built["v"][idx],
            query_channel_states_and_params(
                all_params, list(channel.channel_params or {}), idx
            ),
            delta_t,
        )
        for key, value in init.items():
            states[key] = states[key].at[idx].set(value)
    return cell.append_channel_currents_to_states(states, all_params, delta_t)


def integrate(
    built: JaxleyCell, params: list[dict[str, Any]], delta_t: float, **kwargs: Any
) -> "jax.Array":
    """``jx.integrate`` of the built cell under ``params``, started from their steady state."""
    import jaxley as jx

    return jx.integrate(
        built.cell,
        params=params,
        delta_t=delta_t,
        all_states=initial_states(built.cell, params, delta_t),
        **kwargs,
    )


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
    """The model's config with each free value at its fitted value."""
    config = model.config.as_input()
    (cell,) = config.cells or []

    def quantity(t: Trainable) -> str:
        return f"{values[t.name]!r} {GenericQuantity._normalize_string(t.unit)}"

    writers: dict[str, Callable[[Trainable], None]] = {}

    def param(t: Trainable) -> None:
        _, comp_id, mechanism, name, end = t.target
        comp = next(c for c in cell.biophysics.compartments or [] if c.id == comp_id)
        sp = next(
            p
            for p in comp.section_params or []
            if (p.mechanism, p.param) == (mechanism, name)
        )
        attr = {
            "value": "value",
            "proximal": "proximal_value",
            "distal": "distal_value",
        }[end]
        setattr(sp.distribution, attr, GenericQuantity.validate(quantity(t)))

    def mechanism(t: Trainable) -> None:
        _, mech, name = t.target
        mp = next(
            p
            for p in config.mechanism_params or []
            if (p.mechanism, p.param) == (mech, name)
        )
        mp.value = GenericQuantity.validate(quantity(t))

    def section(t: Trainable) -> None:
        _, sec_id, field = t.target
        sec = next(s for s in cell.topology.sections or [] if s.id == sec_id)
        setattr(sec, field.lower(), quantity(t))

    def model_wide(t: Trainable) -> None:
        setattr(config, t.target[1].lower(), quantity(t))

    def ion(t: Trainable) -> None:
        _, comp_id, species, field = t.target
        if comp_id:
            comp = next(
                c for c in cell.biophysics.compartments or [] if c.id == comp_id
            )
            settings = comp.ions or []
        else:
            settings = config.ions or []
        setting = next(i for i in settings if i.ion == species)
        setattr(setting, _ION[IonField(field)][0], quantity(t))

    writers = {
        "param": param,
        "mechanism": mechanism,
        "section": section,
        "model": model_wide,
        "ion": ion,
    }
    for t in ts:
        writers[t.target[0]](t)
    return config
