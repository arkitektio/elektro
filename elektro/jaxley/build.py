"""A model's cell as a Jaxley cell.

Jaxley hangs a child only off a parent's end, so an interior attachment (a dendrite at
soma(0.7)) is first made a section boundary at the nearest segment edge, then the tree is
rooted at a free end, reversing branches entered from their far end. NEURON runs the split
cell identically (the AIS check measured no difference).
"""

import math
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from elektro_mechanisms import MechanismDefinition
from elektro_mechanisms.emit.jaxley import IonWiring, jaxley_channel
from kanne.scalars import GenericQuantity

from elektro.api.schema import (
    Cell,
    FitTargetKind,
    IonField,
    LinearEnd,
    ModelField,
    NeuronModel,
    NeuronModelConfig,
    Section,
    SectionField,
    SectionParamMapDistribution,
)
from elektro.simulation import pinned_definitions

if TYPE_CHECKING:
    from jaxley.modules.base import View


@dataclass
class Piece:
    """A section, or the part of one between two attachment cuts."""

    id: str
    section: str
    category: str
    x0: float
    x1: float
    length: float
    diam: float
    cm: float
    ra: float
    nseg: int
    parent: tuple[str, float] | None  # (piece id, 0 or 1 on it)
    child_end: int = 0


def _length_um(sec: Section) -> float:
    if sec.length is not None:
        return float(sec.length.to("micrometer").magnitude)
    pts = [
        (
            p.x.to("micrometer").magnitude,
            p.y.to("micrometer").magnitude,
            p.z.to("micrometer").magnitude,
        )
        for p in sec.coords or []
    ]
    return float(sum(math.dist(a, b) for a, b in zip(pts, pts[1:], strict=False)))


class _Bounds(Protocol):
    @property
    def lower(self) -> GenericQuantity: ...
    @property
    def upper(self) -> GenericQuantity: ...
    @property
    def transform(self) -> object: ...


class FreeValueLike(Protocol):
    """A fit spec's free value: the server's ``FreeValue``, or a ``FreeValueInput`` built here."""

    @property
    def kind(self) -> FitTargetKind: ...
    @property
    def cell(self) -> str | None: ...
    @property
    def compartment(self) -> str | None: ...
    @property
    def mechanism(self) -> str | None: ...
    @property
    def param(self) -> str | None: ...
    @property
    def end(self) -> LinearEnd | None: ...
    @property
    def section(self) -> str | None: ...
    @property
    def section_field(self) -> SectionField | None: ...
    @property
    def model_field(self) -> ModelField | None: ...
    @property
    def ion(self) -> str | None: ...
    @property
    def ion_field(self) -> IonField | None: ...
    @property
    def bounds(self) -> _Bounds: ...


def _nseg(
    sec: Section,
    length: float,
    diam: float,
    ra: float,
    cm: float,
    free: Sequence[FreeValueLike] = (),
) -> int:
    """NEURON's segment count; under free geometry, ra or cm the finest a fit may reach (it stays fixed)."""
    if sec.d_lambda is None:
        return int(sec.nseg)
    for f in free:
        kind = FitTargetKind(f.kind)
        if kind == FitTargetKind.SECTION and f.section == sec.id:
            which = SectionField(f.section_field)
        elif kind == FitTargetKind.MODEL and f.model_field in (
            ModelField.RA,
            ModelField.CM,
        ):
            which = SectionField(ModelField(f.model_field).value)
            if getattr(sec, which.value.lower()) is not None:
                continue  # the section's own value wins
        else:
            continue
        if which == SectionField.LENGTH:
            length = max(length, _value_of(f.bounds.upper, "micrometer"))
        elif which == SectionField.DIAM:
            diam = min(diam, _value_of(f.bounds.lower, "micrometer"))
        elif which == SectionField.RA:
            ra = max(ra, _value_of(f.bounds.upper, "ohm*cm"))
        else:
            cm = max(cm, _value_of(f.bounds.upper, "microfarad/cm**2"))
    lam = 1e5 * math.sqrt(diam / (4 * math.pi * 100.0 * ra * cm))
    return int((length / (sec.d_lambda * lam) + 0.9) / 2) * 2 + 1


def pieces(
    cell: Cell, config: NeuronModelConfig, free: Sequence[FreeValueLike] = ()
) -> list[Piece]:
    """The cell's sections, cut at every interior attachment."""
    secs = cell.topology.sections
    by_id = {s.id: s for s in secs}
    ra0 = float(config.ra.to("ohm*cm").magnitude) if config.ra is not None else 35.4
    cm0 = (
        float(config.cm.to("microfarad/cm**2").magnitude)
        if config.cm is not None
        else 1.0
    )
    geometry = {}
    for s in secs:
        if s.category is None:
            raise ValueError(f"Section {s.id} has no category (compartment).")
        length, diam = _length_um(s), float(s.diam.to("micrometer").magnitude)
        ra = float(s.ra.to("ohm*cm").magnitude) if s.ra is not None else ra0
        cm = float(s.cm.to("microfarad/cm**2").magnitude) if s.cm is not None else cm0
        geometry[s.id] = (length, diam, ra, cm, _nseg(s, length, diam, ra, cm, free))

    cuts: dict[str, set[float]] = defaultdict(set)
    for s in secs:
        if s.parent and 0 < s.parent.parent_location < 1:
            n = geometry[s.parent.parent][4]
            x = round(s.parent.parent_location * n) / n
            if 0 < x < 1:
                cuts[s.parent.parent].add(x)

    out: list[Piece] = []
    for s in secs:
        length, diam, ra, cm, nseg = geometry[s.id]
        edges = [0.0, *sorted(cuts[s.id]), 1.0]
        for k, (x0, x1) in enumerate(zip(edges, edges[1:], strict=False)):
            out.append(
                Piece(
                    id=s.id if len(edges) == 2 else f"{s.id}#{k}",
                    section=s.id,
                    category=s.category or "",
                    x0=x0,
                    x1=x1,
                    length=length * (x1 - x0),
                    diam=diam,
                    cm=cm,
                    ra=ra,
                    nseg=max(1, round(nseg * (x1 - x0))),
                    parent=(f"{s.id}#{k - 1}", 1.0) if k else None,
                )
            )
    by_section: dict[str, list[Piece]] = defaultdict(list)
    for p in out:
        by_section[p.section].append(p)
    for s in secs:
        if s.parent is None:
            continue
        parts = by_section[s.id]
        first = parts[0] if s.parent.child_end == 0 else parts[-1]
        first.child_end = int(s.parent.child_end)
        first.parent = _snap(
            by_section[s.parent.parent], s.parent.parent_location, by_id
        )
    return out


def _snap(parts: list[Piece], x: float, by_id: dict[str, Any]) -> tuple[str, float]:
    """A position on a section as (piece, 0 or 1): attachments sit on piece ends."""
    for p in parts:
        if p.x0 - 1e-9 <= x <= p.x1 + 1e-9:
            near = 0.0 if abs(x - p.x0) <= abs(x - p.x1) else 1.0
            return (p.id, near)
    raise ValueError(f"{x} is not on section {parts[0].section}")


def locate(parts: list[Piece], section: str, x: float) -> tuple[str, float]:
    """A section position as (piece, position on it)."""
    for p in parts:
        if p.section == section and p.x0 - 1e-9 <= x <= p.x1 + 1e-9:
            return (p.id, (x - p.x0) / (p.x1 - p.x0))
    raise ValueError(f"No section {section!r} at {x}")


def jaxley_order(parts: list[Piece]) -> list[tuple[Piece, bool, int]]:
    """(piece, reversed, parent branch) in Jaxley order: rooted at a free end, children on ends."""
    uf: dict[tuple[str, int], tuple[str, int]] = {}

    def find(a: tuple[str, int]) -> tuple[str, int]:
        while uf.get(a, a) != a:
            a = uf[a]
        return a

    for p in parts:
        if p.parent:
            pid, x = p.parent
            uf[find((p.id, p.child_end))] = find((pid, int(x)))
    node = {(p.id, e): find((p.id, e)) for p in parts for e in (0, 1)}
    degree: dict[tuple[str, int], int] = defaultdict(int)
    for j in node.values():
        degree[j] += 1
    free = [k for k, j in node.items() if degree[j] == 1]
    root_section = next(p.section for p in parts if p.parent is None)
    start = next((k for k in free if k[0].split("#")[0] == root_section), free[0])
    by_id = {p.id: p for p in parts}
    order: list[tuple[Piece, bool, int]] = []
    seen: set[str] = set()
    queue = [(start[0], start[1] == 1, -1)]  # entered at end 1: reversed
    while queue:
        pid, rev, parent = queue.pop(0)
        if pid in seen:
            continue
        seen.add(pid)
        order.append((by_id[pid], rev, parent))
        me = len(order) - 1
        far = node[(pid, 0 if rev else 1)]
        for (q, e), j in node.items():
            if j == far and q not in seen:
                queue.append((q, e == 1, me))
    if len(order) != len(parts):
        raise ValueError("The cell's sections do not form one tree.")
    return order


def ion_wiring(
    config: NeuronModelConfig, defs: dict[str, MechanismDefinition]
) -> dict[str, IonWiring]:
    """How each species is provided, model-wide: an owned concentration makes it Nernst over that state."""
    styles = {ion.ion: str(ion.style) for ion in config.ions}
    for cell in config.cells:
        for comp in cell.biophysics.compartments:
            for ion in comp.ions:
                if styles.setdefault(ion.ion, str(ion.style)) != str(ion.style):
                    raise NotImplementedError(
                        f"Jaxley takes one style per ion model-wide; {ion.ion} has two."
                    )
    owned = {i.species for d in defs.values() for i in d.ions if i.concentration_state}
    wiring: dict[str, IonWiring] = {}
    for d in defs.values():
        for i in d.ions:
            if i.species in owned:
                wiring[i.species] = IonWiring(erev="nernst", ci="state")
            elif (
                styles.get(i.species, "").endswith("FIXED_REVERSAL")
                or i.species not in styles
            ):
                wiring[i.species] = IonWiring()
            else:
                wiring[i.species] = IonWiring(erev="nernst")
    return wiring


@dataclass
class JaxleyCell:
    """A built Jaxley cell and how the model's places map onto it."""

    cell: Any
    parts: list[Piece]
    index: dict[str, tuple[int, bool]]  # piece id -> (branch, reversed)
    categories: list[str]  # per branch
    definitions: dict[str, MechanismDefinition] = field(default_factory=dict)

    def at(self, section: str, x: float) -> "View":
        """The Jaxley location of ``section(x)``."""
        pid, px = locate(self.parts, section, x)
        branch, rev = self.index[pid]
        return self.cell.branch(branch).loc(1 - px if rev else px)

    def branches(self, category: str) -> list[int]:
        return [i for i, c in enumerate(self.categories) if c == category]

    def section_branches(self, section: str) -> list[int]:
        return sorted(self.index[p.id][0] for p in self.parts if p.section == section)

    def fractions(self, branches: list[int]) -> list[float]:
        """Per compartment of ``branches``, where a linear distribution puts it (see `fractions`)."""
        return fractions(self.parts, self.index, branches)

    def key(self, mechanism: str, name: str) -> str:
        """The Jaxley key of a mechanism's parameter or state."""
        owned = {
            i.concentration_state: f"{i.species}i"
            for i in self.definitions[mechanism].ions
        }
        return owned.get(name) or f"{mechanism}_{name}"


def _value(dist: SectionParamMapDistribution, unit: str, where: str) -> float:
    if not str(dist.kind).endswith("UNIFORM") or dist.value is None:
        raise NotImplementedError(f"{where}: not a uniform value.")
    return _value_of(dist.value, unit)


def _ends(
    dist: SectionParamMapDistribution, unit: str, where: str
) -> tuple[float, float]:
    """A distribution's (proximal, distal) values: equal for a uniform one."""
    if str(dist.kind).endswith("LINEAR"):
        assert dist.proximal_value is not None and dist.distal_value is not None
        return _value_of(dist.proximal_value, unit), _value_of(dist.distal_value, unit)
    if str(dist.kind).endswith("EXPRESSION"):
        raise NotImplementedError(
            f"{where}: Jaxley takes uniform and linear distributions only."
        )
    value = _value(dist, unit, where)
    return value, value


def fractions(
    parts: list[Piece], index: dict[str, tuple[int, bool]], branches: list[int]
) -> list[float]:
    """Per compartment of ``branches``, in Jaxley order, where a linear distribution puts it.

    As NEURON sets it: along the compartment's own section, the distance from its 0 end over
    that of the last segment centre (so a 1-segment section is all distal).
    """
    nseg: dict[str, int] = defaultdict(int)
    for p in parts:
        nseg[p.section] += p.nseg
    on = {index[p.id][0]: p for p in parts}
    out = []
    for b in sorted(branches):
        p, rev = on[b], index[on[b].id][1]
        last = (nseg[p.section] - 0.5) / nseg[p.section]
        for j in range(p.nseg):
            t = (j + 0.5) / p.nseg
            out.append((p.x0 + (1 - t if rev else t) * (p.x1 - p.x0)) / last)
    return out


def build_cell(model: NeuronModel, free: Sequence[FreeValueLike] = ()) -> JaxleyCell:
    """The model's one cell, with its pinned mechanisms and values, states initialised."""
    import jax

    jax.config.update("jax_enable_x64", True)  # float32 changes the gradients
    import jaxley as jx
    from elektro_mechanisms import UNITS

    config = model.config
    if len(config.cells) != 1:
        raise NotImplementedError("The Jaxley backend runs one cell.")
    (cell_def,) = config.cells
    defs = pinned_definitions(model)
    wiring = ion_wiring(config, defs)
    channels = {name: jaxley_channel(d, wiring, name=name) for name, d in defs.items()}
    owners = {
        name for name, d in defs.items() if any(i.concentration_state for i in d.ions)
    }

    parts = pieces(cell_def, config, free)
    order = jaxley_order(parts)
    cell = jx.Cell(
        [jx.Branch(jx.Compartment(), ncomp=p.nseg) for p, _, _ in order],
        parents=[q for _, _, q in order],
    )
    comps = {c.id: c for c in cell_def.biophysics.compartments}
    for i, (p, _, _) in enumerate(order):
        comp = comps.get(p.category)
        if comp is None:
            raise ValueError(f"No compartment {p.category!r} for section {p.section}.")
        for m in sorted(comp.mechanisms, key=lambda m: m not in owners):  # owners first
            cell.branch(i).insert(channels[m])

    def unit(mechanism: str, param: str) -> str:
        p = next((p for p in defs[mechanism].parameters if p.name == param), None)
        if p is None:
            raise ValueError(f"{mechanism} declares no parameter {param!r}.")
        return UNITS[p.dimension]

    for i, (p, _, _) in enumerate(order):
        b = cell.branch(i)
        b.set("length", p.length / p.nseg)
        b.set("radius", p.diam / 2)
        b.set("capacitance", p.cm)
        b.set("axial_resistivity", p.ra)
        comp = comps[p.category]
        for mp in config.mechanism_params:
            if mp.mechanism in comp.mechanisms:
                target = unit(mp.mechanism, mp.param)
                b.set(f"{mp.mechanism}_{mp.param}", _value_of(mp.value, target))
        for sp in comp.section_params:
            key = f"{sp.mechanism}_{sp.param}"
            proximal, distal = _ends(
                sp.distribution,
                unit(sp.mechanism, sp.param),
                f"{p.category} {sp.mechanism}.{sp.param}",
            )
            if proximal == distal:
                b.set(key, proximal)
                continue
            index = {q.id: (k, r) for k, (q, r, _) in enumerate(order)}
            for j, f in enumerate(fractions(parts, index, [i])):
                b.comp(j).set(key, proximal + (distal - proximal) * f)

    cell.set("celsius", float(config.temperature.to("degC").magnitude))
    assert cell.nodes is not None
    columns = set(cell.nodes.columns)
    scopes = [(cell, config.ions)] + [
        (cell.branch(built_branches), c.ions)
        for c in cell_def.biophysics.compartments
        if c.ions
        and (
            built_branches := [i for i, p in enumerate(order) if p[0].category == c.id]
        )
    ]
    for view, settings in scopes:
        for ion in settings:
            sp = ion.ion
            for key, q, u in (
                (f"e{sp}", ion.reversal_potential, "millivolt"),
                (f"{sp}i", ion.internal_concentration, "millimolar"),
                (f"{sp}o", ion.external_concentration, "millimolar"),
            ):
                if q is not None and key in columns:
                    view.set(key, float(q.to(u).magnitude))
    cell.set("v", float(config.v_init.to("millivolt").magnitude))
    cell.init_states()
    return JaxleyCell(
        cell=cell,
        parts=parts,
        index={p.id: (i, rev) for i, (p, rev, _) in enumerate(order)},
        categories=[p.category for p, _, _ in order],
        definitions=defs,
    )


def _value_of(q: GenericQuantity, unit: str) -> float:
    """A quantity in a definition's unit."""
    target = "dimensionless" if unit == "1" else GenericQuantity._normalize_string(unit)
    return float(q.to(target).magnitude)
