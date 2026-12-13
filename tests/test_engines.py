"""One model, two engines: NEURON from generated NMODL, and Jaxley, on the same stimulus array."""

import asyncio
import os
from pathlib import Path

import numpy as np
import pytest
from elektro_mechanisms import MechanismDefinition, definition_hash
from elektro_mechanisms.library import HH, PAS

pytestmark = pytest.mark.neuron
pytest.importorskip("neuron")

from kanne.scalars import Duration, ElectricCurrent  # noqa: E402

from elektro.api.schema import (  # noqa: E402
    Mechanism,
    NeuronModel,
    NeuronModelConfig,
)
from elektro.simulation import CurrentClampStimulus, StateRecord, VRecord  # noqa: E402


def _mechanism(defn: MechanismDefinition) -> Mechanism:
    return Mechanism.model_construct(
        id=defn.name,
        name=defn.name,
        hash=definition_hash(defn),
        definition=defn.model_dump(mode="json"),  # type: ignore[attr-defined]
    )


def _model(soma_params: list[dict[str, object]] | None = None) -> NeuronModel:
    """A soma (20 um, 3 segments) with a 100 um dendrite on soma(1)."""
    leak = {"param": "e", "mechanism": "pas", "trainable": False}
    config = NeuronModelConfig.model_validate(
        {
            "vInit": "-65 mV",
            "temperature": "6.3 degC",
            "ions": [],
            "mechanismParams": [],
            "mechanisms": [
                {"name": "pas", "hash": definition_hash(PAS)},
                {"name": "hh", "hash": definition_hash(HH)},
            ],
            "inputs": [
                {
                    "id": "soma",
                    "cell": "c",
                    "location": "soma",
                    "position": 0.5,
                    "kind": "CURRENT",
                }
            ],
            "cells": [
                {
                    "id": "c",
                    "topology": {
                        "sections": [
                            {
                                "id": "soma",
                                "category": "soma",
                                "nseg": 3,
                                "diam": "20 um",
                                "length": "20 um",
                            },
                            {
                                "id": "dend",
                                "category": "dend",
                                "nseg": 5,
                                "diam": "2 um",
                                "length": "100 um",
                                "parent": {
                                    "parent": "soma",
                                    "parentLocation": 1.0,
                                    "childEnd": 0.0,
                                },
                            },
                        ]
                    },
                    "biophysics": {
                        "compartments": [
                            {
                                "id": "soma",
                                "mechanisms": ["pas", "hh"],
                                "sectionParams": soma_params or [],
                                "ions": [],
                            },
                            {
                                "id": "dend",
                                "mechanisms": ["pas"],
                                "sectionParams": [
                                    leak
                                    | {
                                        "distribution": {
                                            "kind": "UNIFORM",
                                            "value": "-65 mV",
                                        }
                                    }
                                ],
                                "ions": [],
                            },
                        ]
                    },
                }
            ],
        }
    )
    return NeuronModel.model_construct(
        id="local",
        name="local",
        mechanisms=[_mechanism(PAS), _mechanism(HH)],
        config=config,
    )


@pytest.fixture(scope="module")
def neuron_ready(tmp_path_factory: pytest.TempPathFactory) -> None:
    """Compile once; NEURON auto-loads ./x86_64, so run from an empty directory."""
    from elektro.neuron.simulate import aensure_compiled_mechanisms

    os.chdir(tmp_path_factory.mktemp("cwd"))
    os.environ["ELEKTRO_NEURON_CACHE"] = str(Path.cwd() / "cache")
    asyncio.run(aensure_compiled_mechanisms(_model()))


def _neuron(model: NeuronModel, **kw: object):  # noqa: ANN202
    from elektro.neuron.simulate import run_simulation_processed

    return run_simulation_processed(model=model, name="t", **kw)  # type: ignore[arg-type]


def test_values_reach_neuron_in_the_definitions_unit(neuron_ready: None) -> None:
    from neuron import h

    from elektro.neuron.simulate import (
        generated,
        instantiate_cell,
        load_compiled_mechanisms,
    )

    model = _model(
        [
            {
                "param": "gnabar",
                "mechanism": "hh",
                "trainable": False,
                "distribution": {"kind": "UNIFORM", "value": "60 mS/cm2"},
            }
        ]
    )
    load_compiled_mechanisms(h, model)
    mechs = generated(model)
    sections = instantiate_cell(h, model.config.cells[0], model.config, mechs)
    assert getattr(
        sections["soma"](0.5), mechs["hh"].nmodl.attr("gnabar")
    ) == pytest.approx(0.06)


def test_neuron_and_jaxley_agree(neuron_ready: None) -> None:
    pytest.importorskip("jaxley")
    from elektro.jaxley import simulate as jaxley_simulate

    model = _model()
    run = dict(
        duration="60 ms",
        dt="0.025 ms",
        stims=[
            CurrentClampStimulus(
                input_port="soma",
                delay=Duration("10 ms"),
                duration=Duration("40 ms"),
                amp=ElectricCurrent("0.3 nanoampere"),
            )
        ],
        records=[
            VRecord(cell="c", location="soma"),
            VRecord(cell="c", location="dend", position=0.9),
            StateRecord(cell="c", location="soma", variable="hh.m"),
        ],
    )
    ours = _neuron(model, **run)
    theirs = jaxley_simulate(model, **run)  # type: ignore[arg-type]
    *voltages, (gate_n, gate_j) = zip(ours.recordings, theirs.recordings, strict=True)
    for a, b in voltages:
        assert a.values.shape == b.values.shape
        spikes_a = np.flatnonzero((a.values[:-1] < 0) & (a.values[1:] >= 0))
        spikes_b = np.flatnonzero((b.values[:-1] < 0) & (b.values[1:] >= 0))
        assert len(spikes_a) == len(spikes_b) > 0
        assert np.abs(spikes_a - spikes_b).max() <= 4  # 0.1 ms
    assert np.abs(gate_n.values - gate_j.values).max() < 0.05
    assert theirs.engine_version and ours.engine_version
