# Neuron model examples

| Script | What it shows |
| --- | --- |
| `01_basic_model.py` | Pin the library's `pas` and `hh` definitions and create a single-soma model |
| `02_simulate.py` | Run that model on NEURON and on Jaxley with the same stimulus array (`elektro[neuron,jaxley]`) |
| `03_custom_mechanism.py` | Write your own mechanism as a definition and create it on the server |

A mechanism is data (`elektro_mechanisms.MechanismDefinition`), keyed by the hash of its
dynamics. A model's config pins each mechanism it uses by name and hash; compartments and
parameters refer to the name (`{"mechanism": "pas", "param": "g"}`). NEURON runs NMODL
generated from the definition, and Jaxley runs the same definition, differentiably.

Quantities are unit-bearing strings (`"20 um"`, `"0.1 mS/cm2"`); a parameter's value is
converted to its definition's unit before either engine sees it.
