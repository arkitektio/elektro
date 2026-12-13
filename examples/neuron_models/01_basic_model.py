"""A single-soma model pinning the library's pas and hh definitions.

Mechanisms are data: ``aensure_mechanism`` creates a definition on the server (or returns the
one with the same hash), and the model pins it by name and hash.

    python 01_basic_model.py
"""

from arkitekt import App, connect
from elektro_mechanisms.library import HH, PAS
from kanne.scalars import GenericQuantity
from koil import unkoil

from elektro import Elektro
from elektro.api.schema import (
    BiophysicsInput,
    CellInput,
    CompartmentInput,
    DistributionInput,
    InputPortInput,
    ModelConfigInput,
    SectionInput,
    SectionParamMapInput,
    TopologyInput,
)
from elektro.mechanisms import aensure_mechanism, pin


def build_config() -> ModelConfigInput:
    """One soma with pas + hh, and an input port for current injection."""
    topology = TopologyInput(
        sections=[
            SectionInput(
                id="soma", category="soma", nseg=1, diam="20 um", length="20 um"
            )
        ]
    )
    biophysics = BiophysicsInput(
        compartments=[
            CompartmentInput(
                id="soma",
                mechanisms=["pas", "hh"],
                sectionParams=[
                    SectionParamMapInput(
                        param="g",
                        mechanism="pas",
                        distribution=DistributionInput(
                            value=GenericQuantity("0.1 mS/cm2")
                        ),
                    )
                ],
            )
        ]
    )
    return ModelConfigInput(
        cells=[CellInput(id="cell_1", biophysics=biophysics, topology=topology)],
        mechanisms=[pin("pas", PAS), pin("hh", HH)],
        inputs=[InputPortInput(id="soma", cell="cell_1", location="soma")],
        vInit="-65 mV",
        temperature="6.3 degC",
    )


def main() -> None:
    with connect(App("neuron-model-examples", clients=[Elektro])) as rt:
        elektro = rt.require(Elektro)
        for definition in (PAS, HH):
            unkoil(aensure_mechanism, elektro, definition)
        model = elektro.create_neuronmodel(name="single-soma", config=build_config())
        print(
            f"Created {model.name!r} ({model.id}) pinning {[m.name for m in model.mechanisms]}"
        )


if __name__ == "__main__":
    main()
