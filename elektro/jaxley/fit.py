"""Fitting a model's trainable values: bounded transforms, a differentiable rate, the fitted config.

A trainable is one scalar in the config, marked trainable with bounds: a compartment's
mechanism parameter (a linear one: each end), a model-wide mechanism parameter, a section's
length, diameter, ra or cm (a trained length or diameter keeps the segment count as built), the
model's ra, cm, temperature or v_init, or a fixed ion value. It is optimized unconstrained:
``u`` maps into the bounds through a sigmoid, in log space for LOG bounds. Run trained values
through `integrate`, which starts the channels at the steady state of the trained values.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from kanne.scalars import GenericQuantity

from elektro.api.schema import (
    IonField,
    ModelConfigInput,
    ModelField,
    NeuronModel,
    SectionField,
)

from .build import JaxleyCell, _length_um, _value_of

if TYPE_CHECKING:
    import jax
    from jaxley.modules.base import Module


class _Quantity(Protocol):
    def to(self, unit: str) -> Any: ...  # noqa: ANN401


class _Bounds(Protocol):
    @property
    def lower(self) -> GenericQuantity: ...
    @property
    def upper(self) -> GenericQuantity: ...
    @property
    def transform(self) -> object: ...


@dataclass(frozen=True)
class Trainable:
    """One fitted value, in ``unit``: where it lives in the config, and what it sets in Jaxley.

    ``target`` is the config value, which `fitted_config` writes back:
    ``("param", compartment, mechanism, param, "value"|"proximal"|"distal")``,
    ``("mechanism", mechanism, param)``, ``("section", section, field)``, ``("model", field)``
    or ``("ion", compartment or "", ion, field)``. It sets the Jaxley value ``key`` to
    ``value * scale[k]`` on entry k of Jaxley parameter ``group``; trainables sharing a group add.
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


def trainables(model: NeuronModel, built: JaxleyCell) -> list[Trainable]:
    """The model's trainable values, made trainable on ``built`` (in this order).

    Where values overlap the more specific one wins, as the build sets them: a compartment's
    parameter over a model-wide one, a section's ra/cm over the model's, a compartment's ion
    over the model's. A Jaxley value is never trained twice.
    """
    from elektro_mechanisms import UNITS

    config = model.config
    (cell,) = config.cells
    nodes = built.cell.nodes
    every = list(range(len(built.categories)))
    claimed: set[tuple[str, int]] = set()
    groups: list[str] = []
    out: list[Trainable] = []

    def group(key: str, branches: list[int], per_comp: bool = False) -> int:
        if not branches:
            raise ValueError(f"Trainable {key!r} sets nothing in this cell.")
        for b in branches:
            if (key, b) in claimed:
                raise ValueError(f"{key!r} on branch {b} is trained twice.")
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
    ) -> None:
        out.append(
            Trainable(
                name=name,
                target=target,
                unit=unit,
                lower=_value_of(bounds.lower, unit),
                upper=_value_of(bounds.upper, unit),
                log=str(bounds.transform).endswith("LOG"),
                initial=initial,
                key=key,
                group=g,
                scale=tuple(scale),
            )
        )

    def unit_of(mechanism: str, param: str) -> str:
        p = next(p for p in built.definitions[mechanism].parameters if p.name == param)
        return UNITS[p.dimension]

    set_here: dict[
        str, set[tuple[str, str]]
    ] = {}  # compartment -> its own (mechanism, param)
    for comp in cell.biophysics.compartments:
        set_here[comp.id] = {(sp.mechanism, sp.param) for sp in comp.section_params}
        branches = built.branches(comp.id)
        for sp in comp.section_params:
            if not sp.trainable or not branches:
                continue
            assert sp.bounds is not None
            unit, key = unit_of(sp.mechanism, sp.param), f"{sp.mechanism}_{sp.param}"
            name = f"{comp.id} {sp.mechanism}.{sp.param}"
            dist = sp.distribution
            if str(dist.kind).endswith("LINEAR"):
                assert dist.proximal_value is not None and dist.distal_value is not None
                g = group(key, branches, per_comp=True)
                f = built.fractions(branches)
                for end, q, scale in (
                    ("proximal", dist.proximal_value, [1 - x for x in f]),
                    ("distal", dist.distal_value, f),
                ):
                    add(
                        f"{name} {end}",
                        ("param", comp.id, sp.mechanism, sp.param, end),
                        unit,
                        sp.bounds,
                        _value_of(q, unit),
                        key,
                        g,
                        scale,
                    )
            else:
                assert dist.value is not None
                g = group(key, branches)
                add(
                    name,
                    ("param", comp.id, sp.mechanism, sp.param, "value"),
                    unit,
                    sp.bounds,
                    _value_of(dist.value, unit),
                    key,
                    g,
                    [1.0] * len(branches),
                )

    for mp in config.mechanism_params:
        if not mp.trainable:
            continue
        assert mp.bounds is not None
        unit, key = unit_of(mp.mechanism, mp.param), f"{mp.mechanism}_{mp.param}"
        branches = [
            b
            for c in cell.biophysics.compartments
            if mp.mechanism in c.mechanisms
            and (mp.mechanism, mp.param) not in set_here[c.id]
            for b in built.branches(c.id)
        ]
        g = group(key, sorted(branches))
        add(
            f"{mp.mechanism}.{mp.param}",
            ("mechanism", mp.mechanism, mp.param),
            unit,
            mp.bounds,
            _value_of(mp.value, unit),
            key,
            g,
            [1.0] * len(branches),
        )

    own = {s.id: s for s in cell.topology.sections}
    for sec in cell.topology.sections:
        branches = built.section_branches(sec.id)
        on = {built.index[p.id][0]: p for p in built.parts if p.section == sec.id}
        for t in sec.trainables:
            field = SectionField(t.field)
            key, unit, factor = _SECTION[field]
            if field == SectionField.LENGTH:
                initial = _length_um(sec)
            elif field == SectionField.DIAM:
                initial = _in(sec.diam, "micrometer")
            elif field == SectionField.RA:
                initial = _in(sec.ra, "ohm*cm")
            else:
                initial = _in(sec.cm, "microfarad/cm**2")
            # Jaxley's length is per compartment; a piece holds (x1 - x0) of the section.
            scale = [
                (on[b].x1 - on[b].x0) / on[b].nseg if factor is None else factor
                for b in branches
            ]
            g = group(key, branches)
            add(
                f"{sec.id} {field.value.lower()}",
                ("section", sec.id, field.value),
                unit,
                t.bounds,
                initial,
                key,
                g,
                scale,
            )

    for t in config.trainables:
        field = ModelField(t.field)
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
                b
                for b in every
                if getattr(
                    own[
                        next(
                            p.section for p in built.parts if built.index[p.id][0] == b
                        )
                    ],
                    attr,
                )
                is None
            ]
        g = group(key, branches)
        add(
            f"model {field.value.lower()}",
            ("model", field.value),
            unit,
            t.bounds,
            initial,
            key,
            g,
            [1.0] * len(branches),
        )

    def ion_branches(key: str, branches: list[int]) -> list[int]:
        """The branches that hold ``key`` (a mechanism there reads it)."""
        if key not in nodes.columns:
            return []
        held = set(nodes.loc[nodes[key].notna(), "global_branch_index"])
        return [b for b in branches if b in held]

    compartment_ions = [
        (c.id, built.branches(c.id), c.ions) for c in cell.biophysics.compartments
    ]
    for where, branches, ions in compartment_ions:
        for ion in ions:
            for t in ion.trainables:
                field = IonField(t.field)
                attr, pattern, unit = _ION[field]
                key = pattern.format(ion.ion)
                g = group(key, ion_branches(key, branches))
                add(
                    f"{where} {ion.ion} {attr}",
                    ("ion", where, ion.ion, field.value),
                    unit,
                    t.bounds,
                    _in(getattr(ion, attr), unit),
                    key,
                    g,
                    [1.0] * len(ion_branches(key, branches)),
                )
    for ion in config.ions:
        for t in ion.trainables:
            field = IonField(t.field)
            attr, pattern, unit = _ION[field]
            key = pattern.format(ion.ion)
            mine = [  # where no compartment sets this value itself
                b
                for b in every
                if not any(
                    b in branches and getattr(i, attr) is not None
                    for _, branches, ions in compartment_ions
                    for i in ions
                    if i.ion == ion.ion
                )
            ]
            branches = ion_branches(key, mine)
            g = group(key, branches)
            add(
                f"model {ion.ion} {attr}",
                ("ion", "", ion.ion, field.value),
                unit,
                t.bounds,
                _in(getattr(ion, attr), unit),
                key,
                g,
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
    """Jaxley ``params`` for ``integrate``: per group, the sum of its trainables' scaled values."""
    import jax.numpy as jnp

    sums: dict[int, Any] = {}
    keys: dict[int, str] = {}
    for i, t in enumerate(ts):
        term = values[i] * jnp.asarray(t.scale)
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
    """The model's config with each trainable at its fitted value (still trainable, same bounds)."""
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
