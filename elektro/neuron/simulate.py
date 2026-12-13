"""Run a model on NEURON: its pinned definitions compiled from generated NMODL."""

import ast
import asyncio
import hashlib
import logging
import math
import multiprocessing as mp
import os
import platform
import shutil
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from elektro_mechanisms import UNITS, MechanismDefinition
from elektro_mechanisms.emit.nmodl import NmodlMechanism, to_nmodl
from filelock import FileLock, Timeout
from kanne.scalars import Duration, DurationCoercible, GenericQuantity, PintQuantity

from elektro.api.schema import (
    Cell,
    IonStyle,
    NeuronModel,
    NeuronModelConfig,
    SectionParamMapDistribution,
    SimulationEngine,
)
from elektro.simulation import (
    PublishedRun,
    Record,
    RecordedTrace,
    SimulationResults,
    StateRecord,
    Stimulus,
    TimeGrid,
    apublish_simulation,
    build_waveforms,
    pinned_definitions,
    record_unit,
    resolve_noise_seeds,
    stimulus_traces,
)

if TYPE_CHECKING:
    from neuron import nrn
    from neuron.hoc import HocObject

    from elektro.elektro import Elektro

logger = logging.getLogger(__name__)

#: Libraries loaded in this worker process.
_LOADED_DLLS: set[str] = set()


def _cache_root(base: str | None) -> Path:
    """Where compiled libraries live: ``base``, else $ELEKTRO_NEURON_CACHE, else /tmp/neuron_cache."""
    return Path(base or os.environ.get("ELEKTRO_NEURON_CACHE", "/tmp/neuron_cache"))


def _cache_key(model: NeuronModel) -> str:
    """The set of pinned definition hashes: one compiled library per set."""
    hashes = sorted(m.hash for m in model.mechanisms)
    return hashlib.sha256(",".join(hashes).encode()).hexdigest()[:16]


def _library(cache_dir: Path) -> Path:
    if platform.system() == "Windows":
        return cache_dir / "nrnmech.dll"
    ext = "dylib" if platform.system() == "Darwin" else "so"
    return cache_dir / platform.machine() / f"libnrnmech.{ext}"


async def aensure_compiled_mechanisms(
    model: NeuronModel, base_cache_dir: str | None = None
) -> None:
    """Generate and compile the NMODL of a model's pinned definitions, once per set."""
    if not model.mechanisms:
        return
    root = _cache_root(base_cache_dir)
    key = _cache_key(model)
    cache_dir = root / key
    root.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(root / f"{key}.lock"))
    while True:
        try:
            lock.acquire(timeout=0)
            break
        except Timeout:
            await asyncio.sleep(0.5)
    try:
        if _library(cache_dir).exists():
            return
        cache_dir.mkdir(parents=True, exist_ok=True)
        for defn in pinned_definitions(model).values():
            mod = to_nmodl(defn)
            (cache_dir / f"{mod.suffix}.mod").write_text(mod.text)
        beside = Path(sys.executable).parent / "nrnivmodl"
        process = await asyncio.create_subprocess_exec(
            shutil.which("nrnivmodl") or str(beside),
            cwd=str(cache_dir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await process.communicate()
        if process.returncode != 0:
            raise ValueError(f"nrnivmodl failed for {key}:\n{stderr.decode()}")
    finally:
        lock.release()


def load_compiled_mechanisms(
    h: "HocObject", model: NeuronModel, base_cache_dir: str | None = None
) -> None:
    """Load the model's compiled library into this worker (suffixes carry the hash, so no clashes)."""
    if not model.mechanisms:
        return
    path = str(_library(_cache_root(base_cache_dir) / _cache_key(model)))
    if path in _LOADED_DLLS:
        return
    if not Path(path).exists():
        raise FileNotFoundError(
            f"{path} is missing: run aensure_compiled_mechanisms first."
        )
    try:
        h.nrn_load_dll(path)
    except RuntimeError as exc:
        # Another set sharing a definition already registered its suffix: same dynamics.
        if "already exists" not in str(exc):
            raise
    _LOADED_DLLS.add(path)


# Whitelisted names available to distribution expressions. Only pure, total math
# helpers — no I/O, no attribute access, no builtins.
_EXPR_FUNCTIONS: dict[str, Any] = {
    "exp": math.exp,
    "log": math.log,
    "log10": math.log10,
    "sqrt": math.sqrt,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "sinh": math.sinh,
    "cosh": math.cosh,
    "tanh": math.tanh,
    "pow": pow,
}
_EXPR_CONSTANTS: dict[str, float] = {"pi": math.pi, "e": math.e}

# AST node types permitted inside a distribution expression. Anything else
# (attribute access, comprehensions, lambdas, subscripts, calls to non-whitelisted
# names, etc.) is rejected before evaluation.
_EXPR_ALLOWED_NODES = (
    ast.Expression,
    ast.BinOp,
    ast.UnaryOp,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.FloorDiv,
    ast.Mod,
    ast.Pow,
    ast.USub,
    ast.UAdd,
    ast.Constant,
    ast.Name,
    ast.Load,
    ast.Call,
)


def _safe_eval_expression(expression: str, variables: dict[str, float]) -> float:
    """Evaluate a distribution ``expression`` in a restricted, side-effect-free sandbox.

    Only arithmetic over numeric literals, the supplied ``variables`` (``x``, ``d``),
    a small whitelist of math functions/constants, and function calls to those
    functions are allowed. Any other construct raises ``ValueError`` so untrusted
    expressions cannot reach arbitrary code.
    """
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError as e:
        raise ValueError(f"Invalid distribution expression {expression!r}: {e}") from e

    for node in ast.walk(tree):
        if not isinstance(node, _EXPR_ALLOWED_NODES):
            raise ValueError(
                f"Disallowed syntax {type(node).__name__} in distribution expression "
                f"{expression!r}."
            )
        if isinstance(node, ast.Call):
            # Only direct calls to whitelisted function names, no keyword/star args.
            if (
                not isinstance(node.func, ast.Name)
                or node.func.id not in _EXPR_FUNCTIONS
            ):
                raise ValueError(
                    f"Disallowed function call in distribution expression {expression!r}."
                )
            if node.keywords:
                raise ValueError(
                    f"Keyword arguments are not allowed in distribution expression {expression!r}."
                )
        if (
            isinstance(node, ast.Name)
            and node.id not in variables
            and (node.id not in _EXPR_FUNCTIONS and node.id not in _EXPR_CONSTANTS)
        ):
            raise ValueError(
                f"Unknown name {node.id!r} in distribution expression {expression!r}."
            )
        if isinstance(node, ast.Constant) and not isinstance(node.value, (int, float)):
            raise ValueError(
                f"Only numeric literals are allowed in distribution expression {expression!r}."
            )

    names = {**_EXPR_CONSTANTS, **_EXPR_FUNCTIONS, **variables}
    return float(
        eval(compile(tree, "<distribution>", "eval"), {"__builtins__": {}}, names)
    )


# NEURON ``ion_style(name_ion, c_style, e_style, einit, eadvance, cinit)`` argument
# tuples for each ion treatment. See the NEURON docs for the meaning of each flag:
#   - FIXED_REVERSAL: e<ion> is a fixed parameter you set directly.
#   - NERNST: e<ion> is computed once (at init) from fixed concentrations via Nernst.
#   - ACCUMULATED: concentrations are states advanced by an accumulation mechanism and
#     e<ion> follows them via Nernst on every step.
_ION_STYLE_ARGS: dict[str, tuple[int, int, int, int, int]] = {
    "FIXED_REVERSAL": (1, 1, 0, 0, 1),
    "NERNST": (1, 2, 1, 0, 1),
    "ACCUMULATED": (3, 2, 1, 1, 1),
}


def _lambda_f(h: "HocObject", sec: "nrn.Section", freq: float) -> float:
    """The AC length constant of ``sec`` at ``freq`` Hz, in micrometers.

    Mirrors NEURON's stdlib ``lambda_f``: when the section carries 3D points the
    constant is integrated over them, otherwise it falls back to the stylized
    ``diam``. ``Ra`` (Ω·cm) and ``cm`` (µF/cm²) are read off the section, which
    always have NEURON defaults even when unset.
    """
    n3d = int(h.n3d(sec=sec))
    if n3d < 2:
        return 1e5 * math.sqrt(sec.diam / (4 * math.pi * freq * sec.Ra * sec.cm))

    x1 = h.arc3d(0, sec=sec)
    d1 = h.diam3d(0, sec=sec)
    lam = 0.0
    for i in range(1, n3d):
        x2 = h.arc3d(i, sec=sec)
        d2 = h.diam3d(i, sec=sec)
        lam += (x2 - x1) / math.sqrt(d1 + d2)
        x1, d1 = x2, d2
    lam *= math.sqrt(2) * 1e-5 * math.sqrt(4 * math.pi * freq * sec.Ra * sec.cm)
    return sec.L / lam


def _nseg_from_dlambda(h: "HocObject", sec: "nrn.Section", d_lambda: float) -> int:
    """Number of segments for ``sec`` under NEURON's d_lambda rule (odd count).

    ``d_lambda`` is the target fraction of the 100 Hz AC length constant per
    segment. Requires the section's geometry (and Ra/cm) to already be set.
    """
    return int((sec.L / (d_lambda * _lambda_f(h, sec, 100.0)) + 0.9) / 2) * 2 + 1


def _apply_ions(h: "HocObject", sec: "nrn.Section", ions: list[Any]) -> None:
    """Apply per-section ion settings (reversal potential / concentrations / style).

    An ion can only be configured on a section where a mechanism actually uses it
    (NEURON creates the ``<ion>_ion`` mechanism on demand). Ions that are not
    present in the section — e.g. a model-wide default that does not apply to this
    compartment — are skipped rather than raising.
    """
    for ion in ions:
        ion_mech = f"{ion.ion}_ion"
        try:
            present = bool(h.ismembrane(ion_mech, sec=sec))
        except Exception:
            present = False
        if not present:
            logger.debug(
                "Ion %s is not used by any mechanism in section %s; skipping its settings.",
                ion.ion,
                sec.name(),
            )
            continue

        style_args = _ION_STYLE_ARGS[str(IonStyle(ion.style).value)]
        try:
            h.ion_style(ion_mech, *style_args, sec=sec)
            if ion.reversal_potential is not None:
                setattr(
                    sec, f"e{ion.ion}", ion.reversal_potential.to("millivolt").magnitude
                )
            if ion.internal_concentration is not None:
                setattr(
                    sec,
                    f"{ion.ion}i",
                    ion.internal_concentration.to("millimolar").magnitude,
                )
            if ion.external_concentration is not None:
                setattr(
                    sec,
                    f"{ion.ion}o",
                    ion.external_concentration.to("millimolar").magnitude,
                )
        except Exception as e:
            raise ValueError(
                f"Failed to set ion {ion.ion} on section {sec.name()}"
            ) from e


def _magnitude(value: PintQuantity | float, unit: str) -> float:
    """A quantity as a bare number in ``unit`` (a definition's, e.g. ``S/cm2``)."""
    if not isinstance(value, PintQuantity):
        return float(value)
    target = "dimensionless" if unit == "1" else GenericQuantity._normalize_string(unit)
    return float(value.to(target).magnitude)


def _apply_param(
    h: "HocObject",
    sec: "nrn.Section",
    attr: str,
    unit: str,
    dist: SectionParamMapDistribution,
    origin: "nrn.Segment | None",
) -> None:
    """Set ``attr`` along ``sec``: uniform, linear from start to end, or an expression in ``x``, ``d``."""
    kind = str(dist.kind)
    if kind.endswith("UNIFORM"):
        if dist.value is None:
            raise ValueError("A 'uniform' distribution requires a value.")
        setattr(sec, attr, _magnitude(dist.value, unit))
    elif kind.endswith("LINEAR"):
        if dist.proximal_value is None or dist.distal_value is None:
            raise ValueError(
                "A 'linear' distribution requires proximal_value and distal_value."
            )
        proximal = _magnitude(dist.proximal_value, unit)
        distal = _magnitude(dist.distal_value, unit)
        h.distance(0, sec(0))
        reach = max((h.distance(seg) for seg in sec), default=0.0) or 1.0
        for seg in sec:
            setattr(seg, attr, proximal + (distal - proximal) * h.distance(seg) / reach)
    elif kind.endswith("EXPRESSION"):
        if dist.expression is None:
            raise ValueError("An 'expression' distribution requires an expression.")
        # A bare number, in the definition's unit.
        h.distance(0, origin if origin is not None else sec(0))
        for seg in sec:
            value = _safe_eval_expression(
                dist.expression, {"x": seg.x, "d": h.distance(seg)}
            )
            setattr(seg, attr, value)
    else:
        raise ValueError(f"Unknown distribution kind: {dist.kind}")


@dataclass(frozen=True)
class Generated:
    """A pinned definition and its generated NMODL."""

    definition: MechanismDefinition
    nmodl: NmodlMechanism

    def unit(self, param: str) -> str:
        p = next((p for p in self.definition.parameters if p.name == param), None)
        if p is None:
            raise ValueError(f"{self.definition.name} declares no parameter {param!r}.")
        return UNITS[p.dimension]


def generated(model: NeuronModel) -> dict[str, Generated]:
    """The model's pinned definitions with their NMODL, by config name."""
    return {
        name: Generated(defn, to_nmodl(defn))
        for name, defn in pinned_definitions(model).items()
    }


def instantiate_cell(
    h: "HocObject", cell: Cell, config: NeuronModelConfig, mechs: dict[str, Generated]
) -> dict[str, Any]:
    """Build a cell's sections, keyed by section id."""
    h_sections: dict[str, Any] = {}
    for sec_def in cell.topology.sections:
        sec = h.Section(name=f"{cell.id}_{sec_def.id}")
        diam_um = sec_def.diam.to("micrometer").magnitude
        sec.diam = diam_um
        h_sections[sec_def.id] = sec
        if sec_def.coords is not None:
            h.pt3dclear(sec=sec)
            for pt in sec_def.coords:
                h.pt3dadd(
                    pt.x.to("micrometer").magnitude,
                    pt.y.to("micrometer").magnitude,
                    pt.z.to("micrometer").magnitude,
                    diam_um,
                    sec=sec,
                )
        elif sec_def.length is not None:
            sec.L = sec_def.length.to("micrometer").magnitude
        else:
            raise ValueError(
                "Either coords or length must be provided for section geometry"
            )
        ra = sec_def.ra if sec_def.ra is not None else config.ra
        if ra is not None:
            sec.Ra = ra.to("ohm*cm").magnitude
        cm = sec_def.cm if sec_def.cm is not None else config.cm
        if cm is not None:
            sec.cm = cm.to("microfarad/cm**2").magnitude
        if sec_def.d_lambda is not None:
            sec.nseg = _nseg_from_dlambda(h, sec, sec_def.d_lambda)
        else:
            sec.nseg = sec_def.nseg

    for sec_def in cell.topology.sections:
        if sec_def.parent is not None:
            parent = h_sections[sec_def.parent.parent]
            h_sections[sec_def.id].connect(
                parent(sec_def.parent.parent_location), sec_def.parent.child_end
            )

    root = next((s for s in cell.topology.sections if s.parent is None), None)
    origin = h_sections[root.id](0.5) if root is not None else None
    for sec_def in cell.topology.sections:
        sec = h_sections[sec_def.id]
        comp = cell.biophysics.compartment_for_id(sec_def.category)
        assert comp, f"Compartment {sec_def.category} not found."
        for name in comp.mechanisms:
            sec.insert(mechs[name].nmodl.suffix)
        # Model-wide values first, a compartment's own over them.
        for mp_ in config.mechanism_params:
            if mp_.mechanism in comp.mechanisms:
                g = mechs[mp_.mechanism]
                setattr(
                    sec,
                    g.nmodl.attr(mp_.param),
                    _magnitude(mp_.value, g.unit(mp_.param)),
                )
        for param in comp.section_params:
            g = mechs[param.mechanism]
            try:
                _apply_param(
                    h,
                    sec,
                    g.nmodl.attr(param.param),
                    g.unit(param.param),
                    param.distribution,
                    origin,
                )
            except Exception as e:
                raise ValueError(
                    f"Failed to set {param.mechanism}.{param.param}"
                ) from e
        ions = {ion.ion: ion for ion in config.ions} | {
            ion.ion: ion for ion in comp.ions
        }
        _apply_ions(h, sec, list(ions.values()))
    return h_sections


def run_simulation_processed(
    model: NeuronModel,
    duration: DurationCoercible,
    stims: list[Stimulus],
    records: list[Record],
    name: str,
    dt: DurationCoercible,
) -> SimulationResults:
    """Run the model on NEURON (in a worker process) and return what was recorded."""
    import neuron
    from neuron import h

    h.load_file("stdrun.hoc")
    load_compiled_mechanisms(h, model)
    mechs = generated(model)
    config = model.config
    sections = {
        cell.id: instantiate_cell(h, cell, config, mechs) for cell in config.cells
    }
    h.define_shape()

    grid = TimeGrid.of(duration, dt)
    stims = resolve_noise_seeds(stims)
    waves = build_waveforms(stims, config, grid)
    refs: list[Any] = []  # NEURON drops what nothing references
    t_vec = h.Vector(grid.times)
    for (cell, loc, pos, _), wave in waves.items():
        clamp = h.IClamp(sections[cell][loc](pos))
        clamp.delay, clamp.dur = 0, 1e9
        i_vec = h.Vector(wave)
        i_vec.play(clamp._ref_amp, t_vec, True)
        refs += [clamp, i_vec]

    rec_t = h.Vector().record(h._ref_t)
    vecs = []
    for rec in records:
        seg = sections[rec.cell][rec.location](rec.position)
        if isinstance(rec, StateRecord):
            mech, _, var = rec.variable.partition(".")
            ref = getattr(seg, f"_ref_{mechs[mech].nmodl.attr(var)}")
        else:
            ref = seg._ref_v
        vecs.append(h.Vector().record(ref))

    h.dt = grid.dt_ms
    h.steps_per_ms = 1.0 / grid.dt_ms
    h.tstop = grid.total_ms
    h.CVode().active(0)
    h.celsius = config.temperature.to("degC").magnitude
    v_init = config.v_init.to("millivolt").magnitude
    h.v_init = v_init
    h.finitialize(v_init)
    h.continuerun(grid.total_ms)

    time_trace = rec_t.as_numpy().copy()
    recordings = [
        RecordedTrace(
            kind=rec.kind,
            values=vec.as_numpy().copy(),
            unit=record_unit(model, rec),
            cell=rec.cell,
            location=rec.location,
            position=rec.position,
            variable=rec.variable if isinstance(rec, StateRecord) else None,
        )
        for rec, vec in zip(records, vecs, strict=True)
    ]
    return SimulationResults(
        time_trace=time_trace,
        recordings=recordings,
        stimuli=stimulus_traces(waves, len(time_trace)),
        model=model,
        duration=Duration(f"{grid.total_ms} ms"),
        dt=Duration.validate(dt),
        name=name or f"Simulation for {model.name}",
        engine=SimulationEngine.NEURON,
        engine_version=str(neuron.__version__),
        stims=stims,
    )


def _get_isolated_pool() -> ProcessPoolExecutor:
    """A one-task worker: a fresh NEURON per run."""
    return ProcessPoolExecutor(
        max_workers=1, mp_context=mp.get_context("spawn"), max_tasks_per_child=1
    )


async def asimulate(
    model: NeuronModel,
    duration: DurationCoercible,
    stims: list[Stimulus],
    records: list[Record],
    name: str | None = None,
    dt: DurationCoercible = "0.05 ms",
    process_pool: ProcessPoolExecutor | None = None,
) -> SimulationResults:
    """Run the model in a worker process and return its results."""
    await aensure_compiled_mechanisms(model)
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        process_pool or _get_isolated_pool(),
        run_simulation_processed,
        model,
        duration,
        stims,
        records,
        name or f"Simulation for {model.name}",
        dt,
    )


async def arun_simulation(
    elektro: "Elektro",
    model: NeuronModel,
    duration: DurationCoercible,
    stims: list[Stimulus],
    records: list[Record],
    name: str | None = None,
    dt: DurationCoercible = "0.05 ms",
    process_pool: ProcessPoolExecutor | None = None,
) -> PublishedRun:
    """Run the model and publish its outputs, timed onto one clock."""
    result = await asimulate(model, duration, stims, records, name, dt, process_pool)
    return await apublish_simulation(elektro, result)
