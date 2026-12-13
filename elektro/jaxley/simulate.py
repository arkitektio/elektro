"""Run a model on Jaxley, with the same stimulus arrays NEURON plays."""

import asyncio
from typing import TYPE_CHECKING, Any

import numpy as np
from kanne.scalars import Duration, DurationCoercible

from elektro.api.schema import NeuronModel, SimulationEngine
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
    record_unit,
    resolve_noise_seeds,
    stimulus_traces,
)

from .build import JaxleyCell, build_cell

if TYPE_CHECKING:
    from elektro.elektro import Elektro


def record_key(built: JaxleyCell, record: Record) -> str:
    if isinstance(record, StateRecord):
        mech, _, name = record.variable.partition(".")
        return built.key(mech, name)
    return "v"


def simulate(
    model: NeuronModel,
    duration: DurationCoercible,
    stims: list[Stimulus],
    records: list[Record],
    name: str | None = None,
    dt: DurationCoercible = "0.025 ms",
    built: JaxleyCell | None = None,
) -> SimulationResults:
    """Integrate the model on Jaxley. States are shifted one step to sample like NEURON's."""
    import jaxley as jx

    built = built or build_cell(model)
    cell = built.cell
    cell.delete_recordings()
    cell.delete_stimuli()
    grid = TimeGrid.of(duration, dt)
    stims = resolve_noise_seeds(stims)
    waves = build_waveforms(stims, model.config, grid)
    for (_, loc, pos, _), wave in waves.items():
        built.at(loc, pos).stimulate(wave, verbose=False)
    for rec in records:
        built.at(rec.location, rec.position).record(
            record_key(built, rec), verbose=False
        )
    traces = np.asarray(jx.integrate(cell, delta_t=grid.dt_ms, t_max=grid.total_ms))
    n = grid.n_steps + 1

    def sampled(row: np.ndarray, shift: int) -> np.ndarray:
        out = row[shift : shift + n]
        return (
            np.concatenate([out, np.full(n - len(out), out[-1])])
            if len(out) < n
            else out
        )

    recordings = [
        RecordedTrace(
            kind=rec.kind,
            values=sampled(traces[i], 1 if isinstance(rec, StateRecord) else 0),
            unit=record_unit(model, rec),
            cell=rec.cell,
            location=rec.location,
            position=rec.position,
            variable=rec.variable if isinstance(rec, StateRecord) else None,
        )
        for i, rec in enumerate(records)
    ]
    return SimulationResults(
        time_trace=grid.times,
        recordings=recordings,
        stimuli=stimulus_traces(waves, n),
        model=model,
        duration=Duration(f"{grid.total_ms} ms"),
        dt=Duration.validate(dt),
        name=name or f"Simulation for {model.name}",
        engine=SimulationEngine.JAXLEY,
        engine_version=str(jx.__version__),
        stims=stims,
    )


async def asimulate(*args: Any, **kwargs: Any) -> SimulationResults:
    """:func:`simulate` in a thread."""
    return await asyncio.to_thread(simulate, *args, **kwargs)


async def arun_simulation(
    elektro: "Elektro",
    model: NeuronModel,
    duration: DurationCoercible,
    stims: list[Stimulus],
    records: list[Record],
    name: str | None = None,
    dt: DurationCoercible = "0.025 ms",
) -> PublishedRun:
    """Run on Jaxley and publish the outputs, timed onto one clock."""
    result = await asimulate(model, duration, stims, records, name, dt)
    return await apublish_simulation(elektro, result)
