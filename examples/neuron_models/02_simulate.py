"""Create the single-soma model and run it on NEURON and on Jaxley, with the same stimulus.

pip install "elektro[neuron,jaxley]"
python 02_simulate.py
"""

from importlib import import_module

from arkitekt import App, connect
from elektro_mechanisms.library import HH, PAS
from kanne.scalars import Duration, ElectricCurrent
from koil import unkoil

from elektro import Elektro
from elektro.mechanisms import aensure_mechanism
from elektro.simulation import CurrentClampStimulus, StateRecord, VRecord

basic = import_module("01_basic_model")


def main() -> None:
    from elektro import jaxley, neuron

    with connect(App("neuron-model-examples", clients=[Elektro])) as rt:
        elektro = rt.require(Elektro)
        for definition in (PAS, HH):
            unkoil(aensure_mechanism, elektro, definition)
        model = elektro.create_neuronmodel(
            name="single-soma", config=basic.build_config()
        )
        run = dict(
            duration="50 ms",
            dt="0.025 ms",
            stims=[
                CurrentClampStimulus(
                    input_port="soma",
                    amp=ElectricCurrent("0.1 nanoampere"),
                    delay=Duration("10 ms"),
                )
            ],
            records=[
                VRecord(cell="cell_1", location="soma"),
                StateRecord(cell="cell_1", location="soma", variable="hh.m"),
            ],
        )
        for engine in (neuron, jaxley):
            published = unkoil(engine.arun_simulation, elektro, model=model, **run)
            print(
                f"{engine.__name__}: clock {published.clock.name!r}, {len(published.datasets)} datasets"
            )


if __name__ == "__main__":
    main()
