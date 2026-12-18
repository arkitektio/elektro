"""What every engine shares: stimuli as arrays, recordings, results, and publishing a run.

A stimulus is data. Its waveform is built here, once, on the run's time grid; NEURON plays
that array into an IClamp and Jaxley integrates the same array, which is what makes two
engines' runs of one model comparable.
"""

import math
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

import numpy as np
from elektro_mechanisms import MechanismDefinition
from kanne.scalars import Duration, DurationCoercible, ElectricCurrent, Frequency, Unit
from pydantic import BaseModel, Field, model_validator

from elektro.api.schema import (
    ArrayDataset,
    AxisInput,
    AxisType,
    CoordinateAnchorInput,
    CoordinateSystem,
    NeuronModel,
    NeuronModelConfig,
    NeuronModelDerivedFromInput,
    RecordingKind,
    RecordingSiteInput,
    SamplingInput,
    SimulationEngine,
    SimulationStateInput,
    StimulusKind,
    StimulusSiteInput,
    ValueUnitInput,
)

if TYPE_CHECKING:
    from elektro.elektro import Elektro


def pinned_definitions(model: NeuronModel) -> dict[str, MechanismDefinition]:
    """The definitions a model pins, by the name its config uses."""
    by_hash = {m.hash: m.definition for m in model.mechanisms}
    return {
        ref.name: MechanismDefinition.model_validate(by_hash[ref.hash])
        for ref in model.config.mechanisms
    }


# --- where: a section position, or a named input port ---------------------------------


class Placed(BaseModel):
    """A place on the model: an input port's id, or a cell, section and position."""

    cell: str | None = None
    location: str | None = None
    position: float = 0.5
    input_port: str | None = None

    @model_validator(mode="after")
    def _placed(self) -> "Placed":
        if self.input_port is None and (self.cell is None or self.location is None):
            raise ValueError("Name an input_port, or a cell and a location.")
        return self

    def resolve(self, config: NeuronModelConfig) -> tuple[str, str, float]:
        """(cell, section, position), reading an input port off the config."""
        if self.input_port is None:
            assert self.cell is not None and self.location is not None
            return self.cell, self.location, self.position
        port = next((p for p in config.inputs if p.id == self.input_port), None)
        if port is None:
            raise ValueError(
                f"No input port {self.input_port!r}; the model has {[p.id for p in config.inputs]}."
            )
        return port.cell, port.location, port.position


# --- stimuli ---------------------------------------------------------------------------


class StimulusBase(Placed):
    """A current injected at a place, from ``delay`` for ``duration`` (the rest of the run when unset)."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    name: str | None = None
    kind: StimulusKind = StimulusKind.CURRENT
    duration: Duration | None = None
    delay: Duration = Duration("0 ms")

    def window(self, times: np.ndarray, total_ms: float) -> np.ndarray:
        delay = self.delay.to("millisecond").magnitude
        dur = self.duration.to("millisecond").magnitude if self.duration else total_ms
        return (times >= delay) & (times < delay + dur)


class CurrentClampStimulus(StimulusBase):
    """A constant current step."""

    delay: Duration = Duration("100 ms")
    amp: ElectricCurrent = ElectricCurrent("0.1 nanoampere")


class WhiteNoiseStimulus(StimulusBase):
    """Gaussian white noise; ``noise_level`` is the per-sample SD at ``reference_dt``.

    At another ``dt`` the SD scales by ``sqrt(reference_dt / dt)``, keeping the noise power
    (``sigma**2 * dt``) fixed. An unset ``seed`` is drawn at run time and reported back.
    """

    noise_level: ElectricCurrent = ElectricCurrent("0.05 nanoampere")
    reference_dt: Duration = Duration("0.05 ms")
    seed: int | None = None


class SineWaveStimulus(StimulusBase):
    """``amplitude * sin(2*pi*f*(t - delay))``."""

    frequency: Frequency = Frequency("10 Hz")
    amplitude: ElectricCurrent = ElectricCurrent("0.1 nanoampere")


Stimulus = CurrentClampStimulus | WhiteNoiseStimulus | SineWaveStimulus


def resolve_noise_seeds(stims: list[Stimulus]) -> list[Stimulus]:
    """``stims`` with every unseeded white noise given a fresh seed, so the run can be replayed."""
    resolved: list[Stimulus] = []
    for stim in stims:
        if isinstance(stim, WhiteNoiseStimulus) and stim.seed is None:
            seed = int(np.random.SeedSequence().generate_state(1, dtype=np.uint32)[0])
            stim = stim.model_copy(update={"seed": seed})
        resolved.append(stim)
    return resolved


@dataclass(frozen=True)
class TimeGrid:
    """A fixed-step run: ``n_steps`` steps of ``dt_ms`` from 0."""

    dt_ms: float
    n_steps: int

    @classmethod
    def of(cls, duration: DurationCoercible, dt: DurationCoercible) -> "TimeGrid":
        dt_ms = Duration.validate(dt).to("millisecond").magnitude
        total = Duration.validate(duration).to("millisecond").magnitude
        return cls(dt_ms=dt_ms, n_steps=int(round(total / dt_ms)))

    @property
    def total_ms(self) -> float:
        return self.n_steps * self.dt_ms

    @property
    def times(self) -> np.ndarray:
        return np.arange(self.n_steps + 1) * self.dt_ms


Placement = tuple[str, str, float, str | None]  # cell, section, position, input port


def build_waveforms(
    stims: list[Stimulus], config: NeuronModelConfig, grid: TimeGrid
) -> dict[Placement, np.ndarray]:
    """One summed current waveform (nA) per place, on ``grid``. Seeds must be resolved."""
    times = grid.times
    out: dict[Placement, np.ndarray] = {}
    for stim in stims:
        cell, loc, pos = stim.resolve(config)
        wave = out.setdefault((cell, loc, pos, stim.input_port), np.zeros_like(times))
        on = stim.window(times, grid.total_ms)
        if isinstance(stim, CurrentClampStimulus):
            wave[on] += stim.amp.to("nanoampere").magnitude
        elif isinstance(stim, SineWaveStimulus):
            delay = stim.delay.to("millisecond").magnitude
            f = stim.frequency.to("hertz").magnitude
            amp = stim.amplitude.to("nanoampere").magnitude
            wave[on] += amp * np.sin(2 * np.pi * f * (times[on] - delay) / 1000.0)
        else:
            assert stim.seed is not None, "resolve_noise_seeds first"
            ref = stim.reference_dt.to("millisecond").magnitude
            sigma = stim.noise_level.to("nanoampere").magnitude * math.sqrt(
                ref / grid.dt_ms
            )
            rng = np.random.default_rng(stim.seed)
            wave[on] += rng.normal(0.0, sigma, size=int(np.count_nonzero(on)))
    return out


# --- recordings --------------------------------------------------------------------------


class RecordBase(BaseModel):
    """A recording at a cell location."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    name: str | None = None
    cell: str
    location: str
    position: float = 0.5
    kind: RecordingKind = RecordingKind.VOLTAGE


class VRecord(RecordBase):
    """The membrane voltage."""

    kind: Literal[RecordingKind.VOLTAGE] = RecordingKind.VOLTAGE  # type: ignore[assignment]


class StateRecord(RecordBase):
    """A mechanism's state or exposure, ``'<mechanism>.<name>'``."""

    kind: Literal[RecordingKind.STATE] = RecordingKind.STATE  # type: ignore[assignment]
    variable: str


Record = VRecord | StateRecord


@dataclass
class RecordedTrace:
    """One array a run produced, and where it was recorded or injected."""

    kind: Any
    values: "np.ndarray[Any, Any]"
    unit: str
    cell: str
    location: str
    position: float
    variable: str | None = None
    input_port: str | None = None


@dataclass
class SimulationResults:
    """A finished run, before it is published."""

    time_trace: np.ndarray[Any, Any]
    recordings: list[RecordedTrace]
    stimuli: list[RecordedTrace]
    model: NeuronModel
    duration: Duration
    dt: Duration
    name: str
    engine: SimulationEngine = SimulationEngine.NEURON
    engine_version: str | None = None
    #: The stimuli as played, every white-noise seed resolved.
    stims: list[Any] | None = None


def stimulus_traces(
    waves: dict[Placement, np.ndarray], length: int
) -> list[RecordedTrace]:
    """The played waveforms, trimmed or padded (holding the last value) to ``length``."""

    def fit(values: np.ndarray) -> np.ndarray:
        if len(values) >= length:
            return values[:length]
        return np.concatenate([values, np.full(length - len(values), values[-1])])

    return [
        RecordedTrace(
            kind=StimulusKind.CURRENT,
            values=fit(wave),
            unit="nanoampere",
            cell=cell,
            location=loc,
            position=pos,
            input_port=port,
        )
        for (cell, loc, pos, port), wave in waves.items()
    ]


def record_unit(model: NeuronModel, record: Record) -> str:
    """The unit a recording's values are in."""
    if isinstance(record, VRecord):
        return "millivolt"
    from elektro_mechanisms import UNITS, Dimension

    mech, _, name = record.variable.partition(".")
    defn = pinned_definitions(model)[mech]
    dims = {s.name: s.dimension for s in defn.states} | {
        d.name: d.dimension for d in [*defn.derived, *defn.conditional]
    }
    unit = UNITS[dims.get(name, Dimension.DIMENSIONLESS)]
    return "dimensionless" if unit == "1" else unit


# --- publishing ----------------------------------------------------------------------------


@dataclass
class PublishedRun:
    """What publishing a run created: its clock, and the datasets timed onto it."""

    clock: CoordinateSystem
    recordings: list[ArrayDataset]
    stimuli: list[ArrayDataset]

    @property
    def datasets(self) -> list[ArrayDataset]:
        return [*self.recordings, *self.stimuli]


async def aupload_trace(
    elektro: "Elektro",
    recorded: RecordedTrace,
    name: str,
    site: RecordingSiteInput | StimulusSiteInput,
    simulation: SimulationStateInput | None = None,
    derived_from: Sequence[NeuronModelDerivedFromInput] | None = None,
) -> ArrayDataset:
    """One array as an `ArrayDataset`: unit, site and run state on its whole-dataset anchor."""
    is_recording = isinstance(site, RecordingSiteInput)
    return await elektro.acreate_array_dataset(
        data=recorded.values,
        scales=[],
        name=name,
        axes=[AxisInput(name="t", type=AxisType.TIME)],
        anchors=[
            CoordinateAnchorInput(
                axis_anchors=[],
                value_unit=ValueUnitInput(unit=Unit(recorded.unit)),
                recording_site=site if is_recording else None,
                stimulus_site=None if is_recording else site,
                simulation=simulation,
            )
        ],
        derived_from=derived_from,
    )


async def apublish_simulation(
    elektro: "Elektro",
    result: SimulationResults,
    derived_from: Sequence[NeuronModelDerivedFromInput] | None = None,
    stimuli: bool = True,
) -> PublishedRun:
    """One dataset per trace, timed onto one new clock (milliseconds, a sampling law from 0).

    Every recording names the model it ran. ``derived_from`` also makes it part of that model's
    lineage, for a run kept as a result of its own (a fit's). ``stimuli=False`` leaves out the
    waveforms played, when another run already published them.
    """
    dt_ms = result.dt.to("millisecond").magnitude
    state = SimulationStateInput(
        model=result.model.id,
        duration=result.duration,
        dt=result.dt,
        engine=result.engine,
        engine_version=result.engine_version,
    )

    def label(trace: RecordedTrace) -> str:
        what = f" {trace.variable}" if trace.variable else ""
        return f"{result.name} · {trace.cell}/{trace.location}({trace.position}){what}"

    recordings = [
        await aupload_trace(
            elektro,
            trace,
            f"{label(trace)} · recording {index}",
            RecordingSiteInput(
                model=result.model.id,
                kind=trace.kind,
                variable=trace.variable,
                cell=trace.cell,
                location=trace.location,
                position=trace.position,
                label=label(trace),
            ),
            simulation=state,
            derived_from=derived_from,
        )
        for index, trace in enumerate(result.recordings)
    ]
    played = [
        await aupload_trace(
            elektro,
            trace,
            f"{label(trace)} · stimulus {index}",
            StimulusSiteInput(
                model=result.model.id,
                kind=trace.kind,
                input_port=trace.input_port,
                cell=trace.cell,
                location=trace.location,
                position=trace.position,
                label=label(trace),
            ),
        )
        for index, trace in enumerate(result.stimuli if stimuli else [])
    ]
    clock = await elektro.acreate_session(
        name=result.name,
        datasets=[dataset.id for dataset in [*recordings, *played]],
        time_unit=Unit("millisecond"),
        sampling=SamplingInput(
            rate=Frequency(f"{1000.0 / dt_ms} Hz"), t_start=Duration("0 ms")
        ),
    )
    return PublishedRun(clock=clock, recordings=recordings, stimuli=played)
