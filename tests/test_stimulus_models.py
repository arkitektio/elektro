"""Unit tests for the stimulus/record pydantic models in ``elektro.simulation``.

These models carry pint-backed unit quantities (via ``kanne.scalars``); the tests
mirror how the user's script constructs them with pint quantities.
"""

import pytest
from pint import UnitRegistry

from elektro.api.schema import RecordingKind, StimulusKind
from elektro.simulation import (
    CurrentClampStimulus,
    SineWaveStimulus,
    VRecord,
    WhiteNoiseStimulus,
)

ureg = UnitRegistry()
pA = ureg.picoampere
Hz = 1 / ureg.second
ms = ureg.millisecond


def test_vrecord_defaults() -> None:
    """VRecord defaults to position 0.5, voltage kind, and an auto-generated id."""
    rec = VRecord(cell="cell_1", location="soma")
    assert rec.position == 0.5
    assert rec.kind == RecordingKind.VOLTAGE
    assert rec.id  # auto-generated


def test_unique_ids() -> None:
    """Two VRecord instances receive distinct auto-generated ids."""
    a = VRecord(cell="c", location="soma")
    b = VRecord(cell="c", location="soma")
    assert a.id != b.id


def test_current_clamp_defaults_and_units() -> None:
    """CurrentClampStimulus defaults carry explicit units convertible via ``.to``."""
    stim = CurrentClampStimulus(cell="cell_1", location="soma")
    assert stim.kind == StimulusKind.CURRENT
    # Defaults carry explicit units (not dimensionless), so .to(...) works.
    assert stim.amp.to("nanoampere").magnitude == pytest.approx(0.1)
    assert stim.delay.to("millisecond").magnitude == pytest.approx(100.0)


def test_current_clamp_with_pint_quantities() -> None:
    """CurrentClampStimulus accepts pint quantities and converts amp/delay units."""
    stim = CurrentClampStimulus(
        cell="cell_1", location="soma", position=0.5, amp=100 * pA, delay=20 * ms
    )
    # 100 pA == 0.1 nA
    assert stim.amp.to("nanoampere").magnitude == pytest.approx(0.1)
    assert stim.delay.to("millisecond").magnitude == pytest.approx(20.0)


def test_current_clamp_unit_bearing_string_delay() -> None:
    """CurrentClampStimulus parses a unit-bearing string delay like ``"100 ms"``."""
    # The Duration dimension type requires a unit-bearing value; a unit-bearing
    # string is parsed (this is the path the simulation script uses, e.g.
    # ``delay="100 ms"``). Bare numbers are intentionally rejected.
    stim = CurrentClampStimulus(cell="cell_1", location="soma", delay="100 ms")
    assert stim.delay.to("millisecond").magnitude == pytest.approx(100.0)


def test_sine_wave_stimulus_units() -> None:
    """SineWaveStimulus converts pint amplitude and frequency to expected units."""
    stim = SineWaveStimulus(
        cell="cell_1", location="soma", amplitude=80 * pA, frequency=200 * Hz
    )
    assert stim.amplitude.to("nanoampere").magnitude == pytest.approx(0.08)
    assert stim.frequency.to("hertz").magnitude == pytest.approx(200.0)


def test_sine_wave_stimulus_defaults() -> None:
    """SineWaveStimulus defaults carry explicit hertz and ampere units."""
    stim = SineWaveStimulus(cell="cell_1", location="soma")
    # Default frequency carries explicit hertz units.
    assert stim.frequency.to("hertz").magnitude == pytest.approx(10.0)
    assert stim.amplitude.to("nanoampere").magnitude == pytest.approx(0.1)


def test_white_noise_stimulus_defaults() -> None:
    """WhiteNoiseStimulus defaults to a 0.05 nA noise level."""
    stim = WhiteNoiseStimulus(cell="cell_1", location="soma")
    assert stim.noise_level.to("nanoampere").magnitude == pytest.approx(0.05)


# --- waveforms: one array per place, the same for every engine ---------------------

import numpy as np  # noqa: E402
from kanne.scalars import Duration, ElectricCurrent, Frequency  # noqa: E402

from elektro.api.schema import NeuronModelConfig  # noqa: E402
from elektro.simulation import TimeGrid, build_waveforms, resolve_noise_seeds  # noqa: E402

CONFIG = NeuronModelConfig.model_construct(
    inputs=[
        type(
            "Port",
            (),
            {"id": "soma_clamp", "cell": "c", "location": "soma", "position": 0.5},
        )()
    ]
)


def _wave(stims: list, dt: str = "0.025 ms", duration: str = "200 ms") -> np.ndarray:
    (wave,) = build_waveforms(
        resolve_noise_seeds(stims), CONFIG, TimeGrid.of(duration, dt)
    ).values()
    return wave


def _noise(**kwargs: object) -> WhiteNoiseStimulus:
    return WhiteNoiseStimulus.model_validate(
        {"cell": "c", "location": "soma", "noise_level": "0.02 nanoampere", **kwargs}
    )


def test_an_input_port_places_a_stimulus() -> None:
    stim = CurrentClampStimulus(input_port="soma_clamp", delay=Duration("10 ms"))
    (place,) = build_waveforms([stim], CONFIG, TimeGrid.of("50 ms", "0.025 ms"))
    assert place == ("c", "soma", 0.5, "soma_clamp")


def test_seeded_noise_is_reproducible() -> None:
    np.testing.assert_array_equal(_wave([_noise(seed=1)]), _wave([_noise(seed=1)]))
    assert not np.array_equal(_wave([_noise(seed=1)]), _wave([_noise(seed=2)]))


def test_unseeded_noise_reports_its_seed() -> None:
    (played,) = resolve_noise_seeds([_noise()])
    assert isinstance(played, WhiteNoiseStimulus) and played.seed is not None


def test_noise_power_is_dt_invariant() -> None:
    reference = _noise(seed=3, reference_dt="0.05 ms")
    coarse = np.std(_wave([reference], dt="0.05 ms", duration="2000 ms"))
    fine = np.std(_wave([reference], dt="0.0125 ms", duration="2000 ms"))
    assert coarse == pytest.approx(0.02, rel=0.02)
    assert fine == pytest.approx(0.04, rel=0.02)


def test_stimuli_honour_delay_and_duration() -> None:
    sine = SineWaveStimulus(
        cell="c",
        location="soma",
        frequency=Frequency("100 Hz"),
        amplitude=ElectricCurrent("0.1 nanoampere"),
        delay=Duration("50 ms"),
        duration=Duration("100 ms"),
    )
    wave = _wave([sine, _noise(seed=4, delay="50 ms", duration="100 ms")])
    times = TimeGrid.of("200 ms", "0.025 ms").times
    assert np.all(wave[times < 50.0] == 0.0) and np.all(wave[times >= 150.0] == 0.0)
    assert np.any(wave[(times >= 50.0) & (times < 150.0)] != 0.0)
