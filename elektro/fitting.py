"""What every fitter shares: the steps it tried, and how a fit is published.

A fitter is an action that changes a model's free values until a loss is small. What it
compares to what, and how, is its own; this module only says how the outcome is kept, so that
any fitter's result can be looked at the same way:

- the fitted model derives from its parent, the fit spec and every dataset the loss compared
  it to (`apublish_fit`);
- a table of every step derives from the fitted model (`steps_table` has its columns);
- the runs worth looking at, and the recordings they were compared to, are drawn together in
  one experiment (`apublish_comparison`). Which runs those are is the fitter's choice.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from kanne.scalars import Duration, DurationCoercible, Unit

from elektro.api.schema import (
    ArrayDataset,
    AxisType,
    ColumnInput,
    CoordinateSystem,
    CoordinateSystemDerivedFromInput,
    DatasetDerivedFromInput,
    Experiment,
    FitInput,
    FitSpec,
    FitSpecDerivedFromInput,
    ModelConfigInput,
    NeuronModel,
    NeuronModelDerivedFromInput,
    PhysicalAxisInput,
    SparseDataset,
    TableDataset,
)
from elektro.simulation import SimulationResults, apublish_simulation

if TYPE_CHECKING:
    from elektro.elektro import Elektro


class Named(Protocol):
    """Anything with a name and a unit: a `Trainable`, a `Prediction`."""

    @property
    def name(self) -> str: ...
    @property
    def unit(self) -> str | None: ...


@dataclass(frozen=True)
class Prediction:
    """One number the model is asked for: what a target table's row holds the true value of."""

    name: str
    unit: str | None = None


@dataclass(frozen=True)
class Evaluation:
    """What an objective says about some values: the loss, and its gradient in those values.

    ``terms`` are the parts a loss is made of, if it has any. ``predictions`` are numbers worth
    keeping per step: one per row of a target table, in its order. A trace is not (keep it as a
    run, see `apublish_comparison`).
    """

    loss: Any
    gradient: Any
    predictions: Any = ()
    terms: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class FitStep:
    """One step of a fit: the values it tried, in the spec's order, and what they gave."""

    loss: float
    values: tuple[float, ...]
    predictions: tuple[float, ...] = ()
    terms: Mapping[str, float] = field(default_factory=dict)


def fitted_values(
    steps: Sequence[FitStep], values: Sequence[Named]
) -> dict[str, float]:
    """The last step's values by name, as `elektro.jaxley.fitted_config` takes them."""
    return {v.name: x for v, x in zip(values, steps[-1].values, strict=True)}


def steps_table(
    steps: Sequence[FitStep],
    values: Sequence[Named],
    predictions: Sequence[Named] = (),
    loss_name: str = "Loss",
) -> tuple[dict[str, list[Any]], list[ColumnInput]]:
    """The steps as a table, a row per step, and its column declarations.

    Orkestrator reads it by the column names: ``step`` and ``loss``; ``loss_<term>``, a part of
    the loss; ``value_<i>``, the fit spec's i-th free value; ``prediction_<i>``, the model's
    answer to row i of the target table. ``loss_name`` says what the loss is: only fits with
    the same one, to the same target, are compared.
    """
    data: dict[str, list[Any]] = {
        "step": list(range(len(steps))),
        "loss": [s.loss for s in steps],
    }
    columns = [
        ColumnInput(name="step", axis_type=AxisType.INDEX, long_name="Optimizer step"),
        ColumnInput(name="loss", long_name=loss_name),
    ]
    for term in steps[0].terms:
        data[f"loss_{term}"] = [s.terms[term] for s in steps]
        columns.append(ColumnInput(name=f"loss_{term}", long_name=term))
    for prefix, named, rows in (
        ("value", values, [s.values for s in steps]),
        ("prediction", predictions, [s.predictions for s in steps]),
    ):
        if any(len(row) != len(named) for row in rows):
            raise ValueError(
                f"{len(named)} {prefix}s are named, but a step has {[len(r) for r in rows]}."
            )
        for i, n in enumerate(named):
            data[f"{prefix}_{i}"] = [row[i] for row in rows]
            columns.append(
                ColumnInput(
                    name=f"{prefix}_{i}",
                    long_name=n.name,
                    unit=Unit(n.unit) if n.unit else None,
                )
            )
    return data, columns


Target = ArrayDataset | TableDataset | SparseDataset


def _from(target: Target) -> DatasetDerivedFromInput | CoordinateSystemDerivedFromInput:
    if isinstance(target, ArrayDataset):
        return DatasetDerivedFromInput(dataset=target.id)
    return CoordinateSystemDerivedFromInput(
        coordinate_system=target.coordinate_system.id
    )


async def apublish_fit(
    elektro: "Elektro",
    *,
    name: str,
    fit_spec: FitSpec,
    config: ModelConfigInput,
    steps: Sequence[FitStep],
    values: Sequence[Named],
    targets: Sequence[Target],
    optimizer: str,
    loss_name: str = "Loss",
    predictions: Sequence[Named] = (),
    description: str | None = None,
) -> NeuronModel:
    """The fitted model, derived from what it was fitted from and to, and its steps table.

    ``targets`` is every dataset the loss compared the model to. ``steps`` starts at the
    parent's values and ends at the fitted ones (`elektro.jaxley.minimize` returns it so).
    """
    # Built first: a table that can't be made should not leave a model without its steps.
    data, columns = steps_table(steps, values, predictions, loss_name)
    model = await elektro.acreate_neuronmodel(
        name=name,
        config=config,
        description=description,
        derived_from=[
            NeuronModelDerivedFromInput(neuron_model=fit_spec.neuron_model.id),
            FitSpecDerivedFromInput(
                fit_spec=fit_spec.id,
                fit=FitInput(
                    optimizer=optimizer, loss=steps[-1].loss, steps=len(steps) - 1
                ),
            ),
            *map(_from, targets),
        ],
    )
    await elektro.acreate_table_dataset(
        name=f"Fit steps: {name}",
        data=data,
        columns=columns,
        derived_from=[NeuronModelDerivedFromInput(neuron_model=model.id)],
    )
    return model


@dataclass(frozen=True)
class Recorded:
    """A recording the model was compared to, and where its clock's zero sits in the run."""

    dataset: ArrayDataset
    clock: CoordinateSystem
    offset: DurationCoercible = "0 ms"


async def apublish_comparison(
    elektro: "Elektro",
    fitted: NeuronModel,
    runs: Mapping[str, SimulationResults],
    recorded: Mapping[str, Recorded] | None = None,
    name: str | None = None,
) -> Experiment:
    """Publish runs of a fit and draw them in one experiment, over what they were compared to.

    ``runs`` and ``recorded`` are keyed by what their layers are called ("Start", "Fitted",
    "Target"). Each run keeps the model it ran and its own clock, laid into the experiment at
    0. The fitted model's own runs derive from it: that is how the fit finds its experiment, so
    there must be one.
    """
    if not any(run.model.id == fitted.id for run in runs.values()):
        raise ValueError("None of the runs is of the fitted model.")
    experiment = await elektro.acreate_experiment(
        name=name or f"{fitted.name}: traces",
        axes=[
            PhysicalAxisInput(name="t", type=AxisType.TIME, unit=Unit("millisecond"))
        ],
    )
    assert experiment.world is not None
    world = experiment.world.id

    placed: set[str] = set()
    for label, target in (recorded or {}).items():
        if target.clock.id not in placed:
            placed.add(target.clock.id)
            await elektro.acreate_clock_offset(
                clock=target.clock.id,
                onto=world,
                offset=Duration.validate(target.offset),
            )
        await elektro.acreate_trace_layer(
            experiment=experiment.id, dataset=target.dataset.id, name=label
        )

    played: set[tuple[Any, ...]] = set()
    for label, run in runs.items():
        # Runs of one comparison usually get the same input: it is kept and drawn once.
        inputs = {
            (s.cell, s.location, s.position, s.values.tobytes()) for s in run.stimuli
        }
        new_input = not inputs <= played
        played |= inputs
        published = await apublish_simulation(
            elektro,
            run,
            derived_from=[NeuronModelDerivedFromInput(neuron_model=fitted.id)]
            if run.model.id == fitted.id
            else None,
            stimuli=new_input,
        )
        await elektro.acreate_clock_offset(
            clock=published.clock.id, onto=world, offset=Duration("0 ms")
        )
        for trace, dataset in zip(run.recordings, published.recordings, strict=True):
            site = trace.location + (f" {trace.variable}" if trace.variable else "")
            await elektro.acreate_trace_layer(
                experiment=experiment.id,
                dataset=dataset.id,
                name=label if len(run.recordings) == 1 else f"{label} · {site}",
            )
        for dataset in published.stimuli:
            await elektro.acreate_trace_layer(
                experiment=experiment.id, dataset=dataset.id, name=f"Input of {label}"
            )
    return experiment
