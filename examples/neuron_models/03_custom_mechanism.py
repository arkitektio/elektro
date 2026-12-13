"""A mechanism of your own: a passive leak, written as a definition rather than a .mod file.

Expressions use a smooth grammar (exp, log, sqrt, tanh, softplus, sigmoid, exprel, ...; no
abs/max/min), so every run on Jaxley is differentiable. NEURON runs the NMODL generated
from the same definition.

    python 03_custom_mechanism.py
"""

from arkitekt import App, connect
from elektro_mechanisms import CurrentOutput, Dimension, MechanismDefinition, Parameter
from koil import unkoil

from elektro import Elektro
from elektro.mechanisms import aensure_mechanism

LEAK = MechanismDefinition(
    name="customleak",
    description="i = g * (v - e)",
    parameters=[
        Parameter(name="g", dimension=Dimension.CONDUCTANCE_DENSITY, default=0.001),
        Parameter(name="e", dimension=Dimension.VOLTAGE, default=-65.0),
    ],
    currents=[CurrentOutput(value="g * (v - e)")],
)


def main() -> None:
    with connect(App("neuron-model-examples", clients=[Elektro])) as rt:
        elektro = rt.require(Elektro)
        mechanism = unkoil(aensure_mechanism, elektro, LEAK)
        print(
            f"{mechanism.name}: {mechanism.hash[:12]}, parameters {[p.name for p in mechanism.parameters]}"
        )


if __name__ == "__main__":
    main()
