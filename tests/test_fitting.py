"""How a fit is published: the steps table's columns, and the comparison's layers."""

import asyncio
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from kanne.scalars import Duration

from elektro.api.schema import AxisType, RecordingKind, StimulusKind
from elektro.fitting import (
    FitStep,
    Prediction,
    apublish_comparison,
    fitted_values,
    steps_table,
)
from elektro.simulation import RecordedTrace, SimulationResults

VALUES = [Prediction("soma gbar", "S/cm2"), Prediction("v_half", "mV")]
STEPS = [
    FitStep(3.0, (0.1, -40.0), (5.0,), {"rate": 2.0, "width": 1.0}),
    FitStep(1.0, (0.2, -42.0), (6.0,), {"rate": 0.5, "width": 0.5}),
]


def test_the_steps_table_declares_every_column_in_order() -> None:
    data, columns = steps_table(STEPS, VALUES, [Prediction("width", "ms")], "Features")
    assert [c.name for c in columns] == list(data)
    assert list(data) == [
        *("step", "loss", "loss_rate", "loss_width"),
        *("value_0", "value_1", "prediction_0"),
    ]
    assert data["value_1"] == [-40.0, -42.0]
    assert columns[0].axis_type == AxisType.INDEX
    assert (columns[1].long_name, columns[4].unit) == ("Features", "S/cm2")
    assert fitted_values(STEPS, VALUES) == {"soma gbar": 0.2, "v_half": -42.0}


def test_a_prediction_without_a_name_is_refused() -> None:
    with pytest.raises(ValueError, match="predictions are named"):
        steps_table(STEPS, VALUES)


class _Elektro:
    """Records what is created, and hands out ids."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        async def create(**kwargs: Any) -> Any:  # noqa: ANN401
            self.calls.append((name, kwargs))
            id = f"{name}-{len(self.calls)}"
            return SimpleNamespace(id=id, world=SimpleNamespace(id="world"))

        return create

    def of(self, name: str) -> list[dict[str, Any]]:
        return [kwargs for n, kwargs in self.calls if n == name]


def _run(model_id: str, amp: float = 0.1) -> SimulationResults:
    def trace(kind: Any, values: np.ndarray, unit: str) -> RecordedTrace:  # noqa: ANN401
        return RecordedTrace(kind, values, unit, "c", "soma", 0.5)

    return SimulationResults(
        time_trace=np.arange(3) * 0.1,
        recordings=[trace(RecordingKind.VOLTAGE, np.zeros(3), "millivolt")],
        stimuli=[trace(StimulusKind.CURRENT, np.full(3, amp), "nanoampere")],
        model=SimpleNamespace(id=model_id, name=model_id),  # type: ignore[arg-type]
        duration=Duration("0.2 ms"),
        dt=Duration("0.1 ms"),
        name=model_id,
    )


def test_a_comparison_draws_each_run_on_its_own_clock_and_the_input_once() -> None:
    elektro, fitted = _Elektro(), SimpleNamespace(id="fitted", name="fitted")
    runs = {"Start": _run("parent"), "Fitted": _run("fitted")}
    asyncio.run(apublish_comparison(elektro, fitted, runs))  # type: ignore[arg-type]

    layers = [layer["name"] for layer in elektro.of("acreate_trace_layer")]
    assert layers == ["Start", "Input of Start", "Fitted"]
    clocks = [c["clock"] for c in elektro.of("acreate_clock_offset")]
    assert len(set(clocks)) == 2
    # Each output names the model it ran; only the fitted model's is its result.
    outputs = [
        (d["anchors"][0].simulation.model, bool(d["derived_from"]))
        for d in elektro.of("acreate_array_dataset")
        if d["anchors"][0].simulation
    ]
    assert outputs == [("parent", False), ("fitted", True)]


def test_a_comparison_needs_a_run_of_the_fitted_model() -> None:
    fitted = SimpleNamespace(id="fitted", name="fitted")
    with pytest.raises(ValueError, match="fitted model"):
        asyncio.run(apublish_comparison(_Elektro(), fitted, {"Start": _run("parent")}))  # type: ignore[arg-type]
