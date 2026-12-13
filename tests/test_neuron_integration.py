"""Integration tests for the neuron-model workflow against a deployed Elektro.

Create a mechanism from its definition, a NeuronModel pinning it, and (with NEURON
installed) run and publish a simulation and assemble an Experiment from it.

Requires the Docker stack via the ``elektro`` session fixture (conftest.py).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import numpy as np
import pytest
from elektro_mechanisms import definition_hash
from elektro_mechanisms.library import PAS

from elektro.api.schema import (
    BiophysicsInput,
    CellInput,
    CompartmentInput,
    InputPortInput,
    ModelConfigInput,
    SectionInput,
    TopologyInput,
)
from elektro.mechanisms import aensure_mechanism, pin

if TYPE_CHECKING:
    from elektro.elektro import Elektro


def _config() -> ModelConfigInput:
    topology = TopologyInput(
        sections=[
            SectionInput(
                category="soma", id="soma", nseg=1, diam="20 um", length="20 um"
            )
        ]
    )
    biophysics = BiophysicsInput(
        compartments=[CompartmentInput(id="soma", mechanisms=["leak"])]
    )
    return ModelConfigInput(
        cells=[CellInput(id="cell_1", biophysics=biophysics, topology=topology)],
        mechanisms=[pin("leak", PAS)],
        inputs=[InputPortInput(id="soma", cell="cell_1", location="soma")],
        vInit="-65 mV",
        temperature="310.15 K",
    )


@pytest.mark.integration
def test_create_mechanism(elektro: Elektro) -> None:
    """A definition becomes a mechanism keyed by its hash; creating it again returns it."""
    from koil import unkoil

    first = unkoil(aensure_mechanism, elektro, PAS)
    again = unkoil(aensure_mechanism, elektro, PAS)
    assert first.hash == definition_hash(PAS) and again.id == first.id


@pytest.mark.integration
def test_create_neuronmodel_and_config_roundtrip(elektro: Elektro) -> None:
    """A created NeuronModel pins its mechanisms, and its config round-trips to an input."""
    from koil import unkoil

    unkoil(aensure_mechanism, elektro, PAS)
    model = elektro.create_neuronmodel(
        name="single-soma", config=_config(), description="leak-only soma"
    )
    assert [m.hash for m in model.mechanisms] == [definition_hash(PAS)]
    assert model.config.as_input().cell_ids == ["cell_1"]


@pytest.mark.integration
def test_run_simulation_and_experiment(elektro: Elektro) -> None:
    """End-to-end: run a NEURON simulation and assemble an Experiment from it."""
    pytest.importorskip("neuron")

    from kanne.scalars import Duration, ElectricCurrent
    from koil import unkoil

    from elektro.neuron import arun_simulation
    from elektro.simulation import CurrentClampStimulus, VRecord

    unkoil(aensure_mechanism, elektro, PAS)
    model = elektro.create_neuronmodel(name="single-soma-sim", config=_config())

    run = unkoil(
        arun_simulation,
        elektro,
        model=model,
        duration="50 ms",
        records=[VRecord(cell="cell_1", location="soma", position=0.5)],
        stims=[  # pyright: ignore[reportArgumentType]
            CurrentClampStimulus(
                input_port="soma",
                amp=ElectricCurrent("0.1 nanoampere"),
                delay=Duration("10 ms"),
            )
        ],
        dt="0.025 ms",
    )

    # A run is its clock: no run row, just the clock and the datasets timed onto it.
    assert run.clock.id
    assert len(run.recordings) == 1
    assert len(run.stimuli) == 1
    recorded, injected = run.recordings[0], run.stimuli[0]

    # What was run is a spoke on the recording; the stimulus is the run's input and states none.
    recorded_anchor = elektro.get_array_dataset_anchors(recorded.id).anchors[0]
    assert recorded_anchor.simulation is not None
    assert recorded_anchor.simulation.model.id == model.id
    assert recorded_anchor.simulation.dt.to("millisecond").magnitude == pytest.approx(
        0.025
    )
    assert recorded_anchor.recording_site is not None
    assert recorded_anchor.simulation.engine == "NEURON"
    injected_anchor = elektro.get_array_dataset_anchors(injected.id).anchors[0]
    assert injected_anchor.simulation is None
    assert injected_anchor.stimulus_site is not None
    assert injected_anchor.stimulus_site.input_port == "soma"

    # The model's runs are read off the graph: its simulated datasets, grouped by clock.
    sessions = elektro.get_neuron_model_sessions(model.id).sessions
    assert [(s.clock.id, [d.id for d in s.datasets]) for s in sessions] == [
        (run.clock.id, [recorded.id])
    ]

    # The run's clock is the experiment's world: a TRACE layer per dataset timed on it.
    experiment = elektro.create_experiment_from_coordinate_system(
        coordinate_system=run.clock.id, name="single-soma-experiment"
    )
    assert experiment.id
    assert len(experiment.layers_of_kind("TRACE")) == 2 == len(experiment.layers)
    dataset = experiment.data
    assert dataset["traces"].sizes["trace"] == 2
    assert np.asarray(dataset["traces"]).size > 0
    # Timed through the graph: grid -> run clock (= world), in the world's unit.
    step = Duration(
        f"{float(dataset['time'].values[1])} {dataset['time'].attrs['units']}"
    )
    assert step.to("millisecond").magnitude == pytest.approx(0.025)
    assert float(dataset["time"].values[0]) == 0.0
