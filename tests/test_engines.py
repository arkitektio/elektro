"""One model, two engines: NEURON from generated NMODL, and Jaxley, on the same stimulus array."""

import asyncio
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from elektro_mechanisms import MechanismDefinition, definition_hash
from elektro_mechanisms.library import HH, PAS

pytestmark = pytest.mark.neuron
pytest.importorskip("neuron")

from kanne.scalars import Duration, ElectricCurrent  # noqa: E402

from elektro.api.schema import (  # noqa: E402
    BoundsInput,
    FitTargetKind,
    FreeValueInput,
    IonField,
    LinearEnd,
    Mechanism,
    ModelField,
    NeuronModel,
    NeuronModelConfig,
    SectionField,
)
from elektro.simulation import CurrentClampStimulus, StateRecord, VRecord  # noqa: E402


def _mechanism(defn: MechanismDefinition) -> Mechanism:
    return Mechanism.model_construct(
        id=defn.name,
        name=defn.name,
        hash=definition_hash(defn),
        definition=defn.model_dump(mode="json"),  # type: ignore[attr-defined]
    )


Raw = dict[str, Any]


def _model(
    soma_params: list[dict[str, object]] | None = None,
    patch: Callable[[Raw], None] | None = None,
) -> NeuronModel:
    """A soma (20 um, 3 segments) with a 100 um dendrite on soma(1); ``patch`` edits the raw config."""
    leak = {"param": "e", "mechanism": "pas"}
    raw: Raw = {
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
    if patch:
        patch(raw)
    config = NeuronModelConfig.model_validate(raw)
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


def test_a_linear_value_sits_where_neuron_puts_it(neuron_ready: None) -> None:
    """Per compartment, on a split soma and a reversed dendrite: Jaxley's value is NEURON's."""
    pytest.importorskip("jaxley")
    from neuron import h

    from elektro.jaxley import build_cell
    from elektro.neuron.simulate import (
        generated,
        instantiate_cell,
        load_compiled_mechanisms,
    )

    def linear(mechanism: str, param: str, proximal: str, distal: str) -> Raw:
        return {
            "mechanism": mechanism,
            "param": param,
            "distribution": {
                "kind": "LINEAR",
                "proximalValue": proximal,
                "distalValue": distal,
            },
        }

    def patch(raw: Raw) -> None:
        # soma(0.5) is an interior cut, and the dendrite hangs by its 1 end: Jaxley reverses it.
        _dend(raw)["parent"] |= {"parentLocation": 0.5, "childEnd": 1.0}
        soma, dend = raw["cells"][0]["biophysics"]["compartments"]
        soma["sectionParams"] = [linear("hh", "gnabar", "0.05 S/cm2", "0.2 S/cm2")]
        dend["sectionParams"] = [linear("pas", "g", "0.0001 S/cm2", "0.001 S/cm2")]

    model = _model(patch=patch)
    built = build_cell(model)
    assert len(built.parts) == 3 and any(rev for _, rev in built.index.values())
    load_compiled_mechanisms(h, model)
    mechs = generated(model)
    sections = instantiate_cell(h, model.config.cells[0], model.config, mechs)
    nodes = built.cell.nodes
    compared = 0
    for mechanism, param in (("hh", "gnabar"), ("pas", "g")):
        for p in built.parts:
            branch, rev = built.index[p.id]
            here = nodes[nodes["global_branch_index"] == branch][f"{mechanism}_{param}"]
            for j, ours in enumerate(here.to_numpy()):
                t = (j + 0.5) / p.nseg
                x = p.x0 + (1 - t if rev else t) * (p.x1 - p.x0)
                if np.isnan(ours):
                    continue
                theirs = getattr(
                    sections[p.section](x), mechs[mechanism].nmodl.attr(param)
                )
                assert ours == pytest.approx(theirs, rel=1e-9), (p.id, j)
                compared += 1
    assert compared == 3 + 3 + 5  # hh on the soma; pas on the soma and the dendrite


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


def _free(
    kind: FitTargetKind,
    lower: str,
    upper: str,
    transform: str = "LINEAR",
    **target: object,
) -> FreeValueInput:
    bounds = BoundsInput(lower=lower, upper=upper, transform=transform)  # type: ignore[arg-type]
    return FreeValueInput(kind=kind, bounds=bounds, **target)  # type: ignore[arg-type]


def _dend(raw: Raw) -> Raw:
    return raw["cells"][0]["topology"]["sections"][1]


def _soma_comp(raw: Raw) -> Raw:
    return raw["cells"][0]["biophysics"]["compartments"][0]


def _section(field: SectionField, value: str) -> Callable[[Raw, list[float]], None]:
    def patch(raw: Raw, v: list[float]) -> None:
        _dend(raw)[field.value.lower()] = value.format(v[0])

    return patch


def _model_wide(attr: str, unit: str) -> Callable[[Raw, list[float]], None]:
    def patch(raw: Raw, v: list[float]) -> None:
        raw[attr] = f"{v[0]} {unit}"

    return patch


def _mechanism_param(raw: Raw, v: list[float]) -> None:
    raw["mechanismParams"] = [
        {"mechanism": "hh", "param": "gnabar", "value": f"{v[0]} S/cm2"}
    ]


def _ena(raw: Raw, v: list[float]) -> None:
    raw["ions"] = [
        {"ion": "na", "style": "FIXED_REVERSAL", "reversalPotential": f"{v[0]} mV"}
    ]


def _nernst_nao(raw: Raw, v: list[float]) -> None:
    raw["ions"] = [
        {
            "ion": "na",
            "style": "NERNST",
            "internalConcentration": "10 mM",
            "externalConcentration": f"{v[0]} mM",
        }
    ]


def _linear(raw: Raw, v: list[float]) -> None:
    proximal, distal = (v[0], v[1]) if len(v) == 2 else (v[0], 0.12)
    _soma_comp(raw)["sectionParams"] = [
        {
            "mechanism": "hh",
            "param": "gnabar",
            "distribution": {
                "kind": "LINEAR",
                "proximalValue": f"{proximal} S/cm2",
                "distalValue": f"{distal} S/cm2",
            },
        }
    ]


K = FitTargetKind
GNABAR = {"cell": "c", "compartment": "soma", "mechanism": "hh", "param": "gnabar"}


def _end(end: LinearEnd) -> FreeValueInput:
    return _free(K.SECTION_PARAM, "0.01 S/cm2", "1 S/cm2", "LOG", end=end, **GNABAR)


def _model_free(field: ModelField, lower: str, upper: str) -> list[FreeValueInput]:
    return [_free(K.MODEL, lower, upper, model_field=field)]


def _section_free(
    field: SectionField, lower: str, upper: str, transform: str
) -> list[FreeValueInput]:
    return [
        _free(
            K.SECTION,
            lower,
            upper,
            transform,
            cell="c",
            section="dend",
            section_field=field,
        )
    ]


TRAINED = {  # patch, free values, start values, trained values
    "length": (
        _section(SectionField.LENGTH, "{} um"),
        _section_free(SectionField.LENGTH, "50 um", "300 um", "LOG"),
        [100.0],
        [200.0],
    ),
    "diam": (
        _section(SectionField.DIAM, "{} um"),
        _section_free(SectionField.DIAM, "0.5 um", "8 um", "LOG"),
        [2.0],
        [4.0],
    ),
    "section-ra": (
        _section(SectionField.RA, "{} ohm*cm"),
        _section_free(SectionField.RA, "10 ohm*cm", "1000 ohm*cm", "LINEAR"),
        [100.0],
        [300.0],
    ),
    "model-cm": (
        _model_wide("cm", "uF/cm**2"),
        _model_free(ModelField.CM, "0.5 uF/cm**2", "3 uF/cm**2"),
        [1.0],
        [2.0],
    ),
    "temperature": (
        _model_wide("temperature", "degC"),
        _model_free(ModelField.TEMPERATURE, "0 degC", "20 degC"),
        [6.3],
        [12.0],
    ),
    "v-init": (
        _model_wide("vInit", "mV"),
        _model_free(ModelField.V_INIT, "-90 mV", "-50 mV"),
        [-65.0],
        [-75.0],
    ),
    "mechanism-param": (
        _mechanism_param,
        [
            _free(
                K.MECHANISM_PARAM,
                "0.01 S/cm2",
                "1 S/cm2",
                "LOG",
                mechanism="hh",
                param="gnabar",
            )
        ],
        [0.12],
        [0.06],
    ),
    "ena": (
        _ena,
        [
            _free(
                K.ION, "30 mV", "70 mV", ion="na", ion_field=IonField.REVERSAL_POTENTIAL
            )
        ],
        [50.0],
        [40.0],
    ),
    "nernst-nao": (
        _nernst_nao,
        [
            _free(
                K.ION,
                "20 mM",
                "300 mM",
                "LOG",
                ion="na",
                ion_field=IonField.EXTERNAL_CONCENTRATION,
            )
        ],
        [140.0],
        [60.0],
    ),
    "linear": (
        _linear,
        [_end(LinearEnd.PROXIMAL), _end(LinearEnd.DISTAL)],
        [0.12, 0.12],
        [0.24, 0.03],
    ),
    "linear-one-end": (_linear, [_end(LinearEnd.PROXIMAL)], [0.12], [0.24]),
}


@pytest.mark.parametrize("case", list(TRAINED))
def test_a_trained_value_runs_as_the_built_value(case: str) -> None:
    pytest.importorskip("jaxley")
    import jax.numpy as jnp
    import jaxley as jx

    from elektro.jaxley import (
        build_cell,
        fitted_config,
        integrate,
        to_params,
        trainables,
    )

    patch, free, start, trained = TRAINED[case]

    def soma_v(at: list[float], values: list[float]) -> np.ndarray:
        model = _model(patch=lambda raw: patch(raw, at))
        built = build_cell(model, free)
        ts = trainables(model, free, built)
        soma = built.at("soma", 0.5)
        soma.record("v", verbose=False)
        soma.stimulate(jx.step_current(10.0, 30.0, 0.3, 0.025, 50.0), verbose=False)
        params = to_params(jnp.asarray(values), ts)
        if at == values:  # untrained: the traced start is Jaxley's own
            plain = np.asarray(jx.integrate(built.cell, delta_t=0.025)[0])
            ours = np.asarray(integrate(built, params, 0.025)[0])
            assert np.abs(plain - ours).max() < 1e-9
        return np.asarray(integrate(built, params, 0.025)[0])

    as_trained = soma_v(start, trained)
    assert np.abs(as_trained - soma_v(trained, trained)).max() < 1e-9
    assert np.abs(as_trained - soma_v(start, start)).max() > 0.1  # it matters here

    model = _model(patch=lambda raw: patch(raw, start))
    ts = trainables(model, free, build_cell(model, free))
    written = fitted_config(
        model, {t.name: v for t, v in zip(ts, trained, strict=True)}, ts
    )
    expected = _model(patch=lambda raw: patch(raw, trained)).config.as_input()
    assert written.model_dump(mode="json") == expected.model_dump(mode="json")


def test_a_cell_can_be_traced_twice() -> None:
    """A fit differentiates one cell more than once; the first trace must not leak into the next."""
    pytest.importorskip("jaxley")
    import jax
    import jax.numpy as jnp

    from elektro.jaxley import build_cell, integrate, to_params, trainables

    patch, free, start, _ = TRAINED["linear-one-end"]
    model = _model(patch=lambda raw: patch(raw, start))
    built = build_cell(model, free)
    ts = trainables(model, free, built)
    built.at("soma", 0.5).record("v", verbose=False)

    def end_v(values: jax.Array) -> jax.Array:
        return integrate(built, to_params(values, ts), 0.025, t_max=1.0)[0, -1]

    values = jnp.asarray(start)
    assert jnp.isfinite(jax.jit(end_v)(values))
    assert jnp.isfinite(jax.jit(jax.grad(end_v))(values)).all()
