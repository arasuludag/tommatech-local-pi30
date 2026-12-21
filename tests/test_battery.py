"""Tests for the charge tracker.

`battery.py` has no Home Assistant imports, so this runs with plain pytest —
or directly, without pytest installed at all:

    python3 tests/test_battery.py
"""
from __future__ import annotations

import importlib.util
import sys
from datetime import date, timedelta
from pathlib import Path

# Loaded straight from the file rather than as `tommatech_local.battery`: the
# package __init__ imports Home Assistant, and the whole point of battery.py is
# that its logic doesn't need it.
_PATH = (
    Path(__file__).resolve().parents[1]
    / "custom_components" / "tommatech_local" / "battery.py"
)
_spec = importlib.util.spec_from_file_location("tommatech_battery", _PATH)
battery = importlib.util.module_from_spec(_spec)
# Registered before exec: dataclasses resolves field types via sys.modules.
sys.modules["tommatech_battery"] = battery
_spec.loader.exec_module(battery)

BatteryConfig = battery.BatteryConfig
BatteryTracker = battery.BatteryTracker
MAX_SAMPLE_GAP_S = battery.MAX_SAMPLE_GAP_S
STAGE_ABSORPTION = battery.STAGE_ABSORPTION
STAGE_BULK = battery.STAGE_BULK
STAGE_DISCHARGING = battery.STAGE_DISCHARGING
STAGE_FLOAT = battery.STAGE_FLOAT
STAGE_IDLE = battery.STAGE_IDLE

BULK = 57.5
FLOAT = 53.6
DAY = date(2026, 8, 16)


def make_tracker(soc: float = 50.0, **overrides) -> BatteryTracker:
    """A tracker at `soc`. Charge is stored at a flat 0.9 below the plateau
    unless a test opts into the low-SOC efficiency, so each test keeps
    measuring its own concern."""
    params = {
        "capacity_ah": 400.0, "charge_efficiency": 0.9,
        "low_soc_charge_efficiency": 0.9, **overrides,
    }
    tracker = BatteryTracker(BatteryConfig(**params))
    tracker.seed_percent(soc)
    return tracker


def feed(tracker, *, seconds, voltage, charge=0.0, discharge=0.0, start=0.0,
         step=5.0, day=DAY, pv=None, ac_out=None, on_line=False):
    """Push `seconds` of samples at `step` cadence. Returns the end timestamp."""
    now = start
    end = start + seconds
    while now <= end:
        tracker.update(
            voltage=voltage, charge_current=charge, discharge_current=discharge,
            pv_power=pv, ac_output_power=ac_out, load_on_line=on_line,
            bulk_setpoint=BULK, float_setpoint=FLOAT,
            now_monotonic=now, now_local_date=day,
        )
        now += step
    return now - step


# -- counting ----------------------------------------------------------
def test_seed_and_capacity():
    tracker = make_tracker()
    assert tracker.soc_percent == 50.0
    assert tracker.amp_hours == 200.0
    assert tracker.calibrated is False, "a seed is a guess, not a calibration"


def test_charge_integration_applies_efficiency():
    tracker = make_tracker()
    # 40 A for 1 h at 0.9 efficiency = 36 Ah on top of 200 Ah.
    feed(tracker, seconds=3600, voltage=52.0, charge=40.0)
    assert tracker.amp_hours == 236.0


def test_charge_uses_the_ammeter_not_the_balance():
    """An absurd balance is ignored; the charge reading is what counts."""
    tracker = make_tracker(inverter_idle_w=52.0)
    feed(tracker, seconds=3600, voltage=52.0, charge=40.0, pv=0.0, ac_out=5000.0)
    # 40 A less the inverter's own 1 A, at 0.9.
    assert tracker.amp_hours == 235.1


def test_charge_reading_is_net_of_the_inverters_own_draw():
    """On the reference unit PV minus load minus this reading closed to within
    a few tens of watts at every power level, which no real inverter manages:
    the reading is derived from PV and load, and still contains whatever the
    inverter itself consumes. 10 A at 50 V with a 50 W draw is 9 A into the bank.
    """
    tracker = make_tracker(inverter_idle_w=50.0)
    feed(tracker, seconds=3600, voltage=50.0, charge=10.0, pv=600.0, ac_out=100.0)
    assert tracker.amp_hours == 208.1


def test_charge_below_the_inverters_own_draw_counts_as_nothing():
    """Not as a drain. PI30 reports whole amps, so 1 A is noise either way,
    and booking it as a drain would bleed a floating bank the charger is
    holding up."""
    tracker = make_tracker(inverter_idle_w=55.0)
    feed(tracker, seconds=3600, voltage=FLOAT, charge=1.0, pv=150.0, ac_out=100.0)
    assert tracker.amp_hours == 200.0
    assert tracker.net_power_w == 0.0


def test_tail_test_reads_the_raw_charge_current():
    """The tail threshold was set against the raw reading. Correcting it too
    would latch "full" about an amp earlier, on a less full bank."""
    tracker = make_tracker(inverter_idle_w=55.0)
    feed(tracker, seconds=1200, voltage=BULK, charge=8.5, pv=700.0, ac_out=200.0)
    assert tracker.absorption_complete_today is False


def test_plateau_charge_uses_the_absorption_efficiency():
    """At the setpoint a growing share of the current goes into gassing and
    recombination rather than storage. Booked at the bulk efficiency, it ran
    the reference counter about 4 Ah high per sunny day.

    20 A for an hour from 90 %: the first 30 s are still the uncommitted
    stage, at 0.9, the rest is committed Absorption, at 0.75.
    """
    tracker = make_tracker(soc=90.0, absorption_charge_efficiency=0.75)
    feed(tracker, seconds=3600, voltage=BULK, charge=20.0)
    assert tracker.stage == STAGE_ABSORPTION
    expected = 360.0 + 20.0 * (0.9 * 30 + 0.75 * 3570) / 3600
    assert abs(tracker.amp_hours - expected) < 0.06, tracker.amp_hours


def test_plateau_below_85_percent_uses_the_bulk_curve():
    """A cold bank, or a generator charging hard, reaches the setpoint well
    before it is full: at 55-65 % on the reference bank. That is still bulk
    as far as storage goes, and booking it at the plateau figure ran the
    counter low."""
    tracker = make_tracker(
        soc=55.0, low_soc_charge_efficiency=0.98, absorption_charge_efficiency=0.75
    )
    feed(tracker, seconds=120, voltage=BULK, charge=20.0)
    assert tracker.stage == STAGE_ABSORPTION
    assert tracker.net_power_w == round(20.0 * 0.98 * BULK, 1)


def test_low_soc_bulk_charge_is_almost_all_stored():
    """Well below full, lead-acid stores nearly all of its charge current.
    Booked at 0.9 for two weeks of 35-65 % cycling, the reference counter
    ended up reading roughly 20 points low."""
    tracker = make_tracker(soc=40.0, low_soc_charge_efficiency=0.98)
    feed(tracker, seconds=3600, voltage=52.0, charge=20.0)
    assert tracker.amp_hours == 179.6, "160 Ah + 20 A x 0.98"


def test_bulk_efficiency_ramps_between_60_and_85_percent():
    tracker = make_tracker(soc=72.5, low_soc_charge_efficiency=0.98)
    tracker.update(voltage=52.0, charge_current=10.0, discharge_current=0.0,
                   bulk_setpoint=BULK, float_setpoint=FLOAT,
                   now_monotonic=0.0, now_local_date=DAY)
    assert tracker.net_power_w == round(10.0 * 0.94 * 52.0, 1), "halfway: 0.94"


def test_bulk_efficiency_above_85_percent_is_the_charge_efficiency():
    tracker = make_tracker(soc=90.0, low_soc_charge_efficiency=0.98)
    tracker.update(voltage=52.0, charge_current=10.0, discharge_current=0.0,
                   bulk_setpoint=BULK, float_setpoint=FLOAT,
                   now_monotonic=0.0, now_local_date=DAY)
    assert tracker.net_power_w == round(10.0 * 0.90 * 52.0, 1)


def test_low_soc_efficiency_defaults_to_098():
    assert BatteryConfig().low_soc_charge_efficiency == 0.98


def test_bulk_charge_keeps_the_charge_efficiency():
    tracker = make_tracker(absorption_charge_efficiency=0.75)
    feed(tracker, seconds=3600, voltage=52.0, charge=40.0)
    assert tracker.stage == STAGE_BULK
    assert tracker.amp_hours == 236.0


def test_float_charge_uses_the_absorption_efficiency():
    tracker = make_tracker(soc=90.0, absorption_charge_efficiency=0.75)
    end = feed(tracker, seconds=600, voltage=BULK, charge=20.0)
    feed(tracker, seconds=120, voltage=FLOAT, charge=5.0, start=end + 5)
    assert tracker.stage == STAGE_FLOAT
    assert tracker.net_power_w == round(5.0 * 0.75 * FLOAT, 1)


def test_absorption_efficiency_defaults_to_the_fitted_value():
    assert BatteryConfig().absorption_charge_efficiency == 0.75


def test_short_gap_is_bridged_with_the_mean_of_both_sides():
    """The collector goes silent for up to ~9 minutes before it drops the
    connection. Dropping those intervals is not neutral: it books zero
    current for them, and on the reference system that lost ~2.5 Ah a day,
    mostly charge. The mean of the samples either side is the least-biased
    guess for a gap that short.

    40 A and 32 A at 0.9 are 36 and 28.8 A net; their mean, 32.4 A, over
    5 minutes is 2.7 Ah.
    """
    tracker = make_tracker()
    tracker.update(voltage=52.0, charge_current=40.0, discharge_current=0.0,
                   bulk_setpoint=BULK, float_setpoint=FLOAT,
                   now_monotonic=0.0, now_local_date=DAY)
    tracker.update(voltage=52.0, charge_current=32.0, discharge_current=0.0,
                   bulk_setpoint=BULK, float_setpoint=FLOAT,
                   now_monotonic=300.0, now_local_date=DAY)
    assert tracker.amp_hours == 202.7


def test_short_gap_bridges_a_drain_too():
    tracker = make_tracker()
    tracker.update(voltage=49.0, charge_current=0.0, discharge_current=10.0,
                   bulk_setpoint=BULK, float_setpoint=FLOAT,
                   now_monotonic=0.0, now_local_date=DAY)
    tracker.update(voltage=49.0, charge_current=0.0, discharge_current=20.0,
                   bulk_setpoint=BULK, float_setpoint=FLOAT,
                   now_monotonic=600.0, now_local_date=DAY)
    assert tracker.amp_hours == 197.5


def test_bridged_gap_is_not_absorption_time():
    """A bridge estimates charge. It is not evidence the bank sat at the
    setpoint, so it earns no absorption minutes."""
    tracker = make_tracker()
    end = feed(tracker, seconds=60, voltage=BULK, charge=20.0)
    feed(tracker, seconds=60, voltage=BULK, charge=20.0, start=end + 600)
    assert tracker.absorption_minutes_today < 2.0, tracker.absorption_minutes_today


def test_bridge_needs_a_valid_sample_before_the_gap():
    """A sample with readings missing leaves no current to bridge from."""
    tracker = make_tracker()
    tracker.update(voltage=52.0, charge_current=40.0, discharge_current=0.0,
                   bulk_setpoint=BULK, float_setpoint=FLOAT,
                   now_monotonic=0.0, now_local_date=DAY)
    tracker.update(voltage=None, charge_current=None, discharge_current=None,
                   bulk_setpoint=BULK, float_setpoint=FLOAT,
                   now_monotonic=5.0, now_local_date=DAY)
    tracker.update(voltage=52.0, charge_current=40.0, discharge_current=0.0,
                   bulk_setpoint=BULK, float_setpoint=FLOAT,
                   now_monotonic=305.0, now_local_date=DAY)
    assert tracker.amp_hours == 200.0


def test_long_gap_is_not_integrated():
    """A collector drop or HA restart must not invent charge."""
    tracker = make_tracker()
    tracker.update(voltage=52.0, charge_current=40.0, discharge_current=0.0,
                   pv_power=None, ac_output_power=None,
                   bulk_setpoint=BULK, float_setpoint=FLOAT,
                   now_monotonic=0.0, now_local_date=DAY)
    tracker.update(voltage=52.0, charge_current=40.0, discharge_current=0.0,
                   pv_power=None, ac_output_power=None,
                   bulk_setpoint=BULK, float_setpoint=FLOAT,
                   now_monotonic=MAX_SAMPLE_GAP_S + 3600, now_local_date=DAY)
    assert tracker.amp_hours == 200.0


def test_soc_clamps_at_both_ends():
    tracker = make_tracker()
    feed(tracker, seconds=36000, voltage=52.0, charge=60.0)
    assert tracker.soc_percent == 99.0, "no re-zero today, so 100% is out of reach"
    tracker2 = make_tracker()
    feed(tracker2, seconds=36000, voltage=48.0, discharge=60.0)
    assert tracker2.soc_percent == 0.0


# -- the uncalibrated ceiling -------------------------------------------
def test_integral_alone_stops_short_of_full_and_keeps_the_rest():
    """Seen live: the counter hit 100% with 13-22 A still going in."""
    tracker = make_tracker()          # 200 Ah
    # 40 A for 10 h at 0.9 = 360 Ah booked; only 196 Ah of it fits under 99%.
    feed(tracker, seconds=36000, voltage=52.0, charge=40.0)
    assert tracker.soc_percent == 99.0
    assert abs(tracker.overshoot_ah - (360.0 - 196.0)) < 0.5


def test_rezero_reports_how_far_the_counter_had_drifted():
    tracker = make_tracker()
    # 40 A for 6 h at 0.9 = 216 Ah on top of 200: 196 fits under 99%, 20 refused.
    end = feed(tracker, seconds=21600, voltage=52.0, charge=40.0)
    assert tracker.soc_percent == 99.0
    assert abs(tracker.overshoot_ah - 20.0) < 0.05
    # An hour at the setpoint still taking 30 A (22.5 Ah booked at the plateau
    # efficiency), then the tail.
    end = feed(tracker, seconds=3600, voltage=BULK, charge=30.0, start=end + 5)
    end = feed(tracker, seconds=1000, voltage=BULK, charge=6.0, start=end + 5)
    assert tracker.calibrated is True
    assert tracker.soc_percent == 100.0
    assert tracker.last_calibrated == DAY
    assert tracker.overshoot_ah == 0.0, "spent on the measurement"
    # Booked in total: 200 + 216 + 22.5 + ~1.1 during the 15 min tail hold =
    # 439.7 Ah, against a bank that turned out to hold 400.
    error = tracker.last_calibration_error_ah
    assert error is not None and abs(error - 39.7) < 0.3, error


def test_rezero_from_below_reports_a_negative_error():
    tracker = make_tracker()          # 200 Ah, and the bank turns out full
    feed(tracker, seconds=1000, voltage=BULK, charge=6.0)
    assert tracker.calibrated is True
    error = tracker.last_calibration_error_ah
    assert error is not None and -200.0 < error < -197.0, error


def test_after_the_rezero_the_counter_may_sit_at_full():
    tracker = make_tracker()
    end = feed(tracker, seconds=1000, voltage=BULK, charge=6.0)
    feed(tracker, seconds=3600, voltage=FLOAT, charge=5.0, start=end + 5)
    assert tracker.soc_percent == 100.0
    assert tracker.overshoot_ah == 0.0, "float on a proven-full bank is not drift"


def test_ceiling_never_pulls_yesterdays_full_down():
    """A float-maintained bank sits at 100% across midnight; that is not drift."""
    tracker = make_tracker()
    end = feed(tracker, seconds=1000, voltage=BULK, charge=6.0)
    assert tracker.soc_percent == 100.0
    end = feed(tracker, seconds=600, voltage=FLOAT, charge=2.0, start=end + 5,
               day=DAY + timedelta(days=1))
    assert tracker.soc_percent == 100.0
    assert tracker.overshoot_ah == 0.0, "never drained, so still proven full"
    # Once it has drained, coming back up without a re-zero is drift again.
    end = feed(tracker, seconds=3600, voltage=49.0, discharge=20.0, start=end + 5,
               day=DAY + timedelta(days=1))
    feed(tracker, seconds=7200, voltage=52.0, charge=20.0, start=end + 5,
         day=DAY + timedelta(days=1))
    assert tracker.soc_percent == 99.0
    assert tracker.overshoot_ah > 10.0


def test_discharge_below_the_ceiling_is_unaffected():
    tracker = make_tracker()
    feed(tracker, seconds=36000, voltage=52.0, charge=60.0)
    feed(tracker, seconds=3600, voltage=49.0, discharge=10.0, start=36005)
    assert tracker.amp_hours == 386.0, "396 Ah at the ceiling, minus 10 Ah"


# -- discharge reconstruction ------------------------------------------
def test_discharge_reconstructed_when_ammeter_sleeps():
    """The real bug: at ~105 W the ammeter read 0.6 W. It must not read as idle.

    300 W load / 0.92 + 30 W idle = 356.1 W = 7.12 A at 50 V.
    """
    tracker = make_tracker(inverter_efficiency=0.92, inverter_idle_w=30.0)
    feed(tracker, seconds=3600, voltage=50.0, discharge=0.0, pv=0.0, ac_out=300.0)
    assert tracker.stage == STAGE_IDLE, "the inverter still claims nothing is moving"
    assert tracker.amp_hours == 192.9, "but the bank was drained anyway"


def test_pv_offsets_the_reconstructed_discharge():
    tracker = make_tracker(inverter_efficiency=0.92, inverter_idle_w=30.0)
    # PV exactly covers load + losses, so nothing should come out of the bank.
    feed(tracker, seconds=3600, voltage=50.0, discharge=0.0, pv=356.087, ac_out=300.0)
    assert tracker.amp_hours == 200.0


def test_larger_drain_wins():
    """If the ammeter ever reads high, believe it — erring low on SOC is safe."""
    tracker = make_tracker(inverter_efficiency=0.92, inverter_idle_w=30.0)
    feed(tracker, seconds=3600, voltage=50.0, discharge=20.0, pv=0.0, ac_out=300.0)
    assert tracker.amp_hours == 180.0, "20 A ammeter beats the 7.1 A balance"


def test_discharge_falls_back_to_ammeter_without_balance_inputs():
    tracker = make_tracker()
    feed(tracker, seconds=3600, voltage=50.0, discharge=20.0)
    assert tracker.amp_hours == 180.0


def test_load_on_line_is_not_drained_from_the_bank():
    """Grid, generator or V2L on the AC input: the load is not on the bank.

    In Line mode the inverter passes the input straight through to the load.
    The balance above would still charge the whole load to the battery
    whenever the charge ammeter reads zero — 300 W of load becoming a 7 A
    phantom drain.
    """
    tracker = make_tracker(inverter_efficiency=0.92, inverter_idle_w=30.0)
    feed(tracker, seconds=3600, voltage=50.0, pv=0.0, ac_out=300.0, on_line=True)
    assert tracker.amp_hours == 200.0, "the AC input carried the load, not the bank"
    assert tracker.net_power_w == 0.0


def test_ac_charging_on_line_counts_the_charge_ammeter():
    """The charger is fed from the AC input; the charge ammeter still sees it.

    So does the inverter's own draw, which is why none of it is taken off
    the charge reading here.
    """
    tracker = make_tracker(inverter_idle_w=50.0)
    feed(tracker, seconds=3600, voltage=50.0, charge=2.0, pv=0.0, ac_out=300.0,
         on_line=True)
    assert tracker.amp_hours == 201.8, "2 A at 0.9 for an hour"


def test_ammeter_drain_still_counts_on_line():
    """If the bank does report a drain in Line mode, it is not discarded."""
    tracker = make_tracker()
    feed(tracker, seconds=3600, voltage=50.0, discharge=5.0, pv=0.0, ac_out=300.0,
         on_line=True)
    assert tracker.amp_hours == 195.0


def test_net_power_is_signed():
    tracker = make_tracker(inverter_efficiency=0.92, inverter_idle_w=30.0)
    feed(tracker, seconds=60, voltage=52.0, charge=40.0)
    assert tracker.net_power_w > 0
    tracker2 = make_tracker(inverter_efficiency=0.92, inverter_idle_w=30.0)
    feed(tracker2, seconds=60, voltage=50.0, pv=0.0, ac_out=300.0)
    assert tracker2.net_power_w < 0


# -- stage detection ---------------------------------------------------
def test_stage_classification():
    cases = [
        (52.0, 40.0, 0.0, STAGE_BULK),
        (BULK, 20.0, 0.0, STAGE_ABSORPTION),
        (BULK + 0.4, 12.0, 0.0, STAGE_ABSORPTION),   # overshoot still counts
        # Float voltage on a bank that has not absorbed today is a bulk ramp
        # crawling through the band, not a float — see the regressions below.
        (FLOAT, 3.0, 0.0, STAGE_BULK),
        (50.0, 0.0, 15.0, STAGE_DISCHARGING),
        (51.0, 0.0, 0.0, STAGE_IDLE),
    ]
    for voltage, charge, discharge, expected in cases:
        tracker = make_tracker()
        feed(tracker, seconds=60, voltage=voltage, charge=charge, discharge=discharge)
        assert tracker.stage == expected, f"{voltage} V / {charge} A -> {tracker.stage}"


def test_plateau_tolerance_covers_regulation_wander():
    """The reference unit sits roughly +/-0.3 V off its setpoint."""
    tracker = make_tracker()
    feed(tracker, seconds=60, voltage=BULK - 0.3, charge=20.0)
    assert tracker.stage == STAGE_ABSORPTION


def test_brief_wander_does_not_reset_the_plateau():
    tracker = make_tracker(pinned_hold_s=600.0)
    end = feed(tracker, seconds=900, voltage=BULK, charge=20.0)
    assert tracker.voltage_pinned is True

    # 15 s off the plateau — shorter than the debounce, so nothing resets.
    end = feed(tracker, seconds=15, voltage=BULK - 0.9, charge=30.0, start=end + 5)
    assert tracker.stage == STAGE_ABSORPTION
    assert tracker.voltage_pinned is True

    # A sustained departure does commit.
    feed(tracker, seconds=60, voltage=BULK - 0.9, charge=30.0, start=end + 5)
    assert tracker.stage == STAGE_BULK
    assert tracker.voltage_pinned is False


def test_voltage_pinned_requires_hold():
    tracker = make_tracker(pinned_hold_s=600.0)
    end = feed(tracker, seconds=300, voltage=BULK, charge=20.0)
    assert tracker.voltage_pinned is False, "5 min is not yet a plateau"
    feed(tracker, seconds=400, voltage=BULK, charge=20.0, start=end + 5)
    assert tracker.voltage_pinned is True


def test_unobserved_time_does_not_pin_the_voltage():
    tracker = make_tracker(pinned_hold_s=600.0)
    end = feed(tracker, seconds=120, voltage=BULK, charge=20.0)
    feed(tracker, seconds=0, voltage=BULK, charge=20.0, start=end + 900)
    assert tracker.voltage_pinned is False, "2 watched minutes, not 10"


def test_unobserved_time_does_not_commit_a_pending_stage():
    tracker = make_tracker()
    end = feed(tracker, seconds=60, voltage=52.0, charge=20.0)
    assert tracker.stage == STAGE_BULK
    feed(tracker, seconds=0, voltage=BULK, charge=20.0, start=end + 5)
    feed(tracker, seconds=0, voltage=BULK, charge=20.0, start=end + 300)
    assert tracker.stage == STAGE_BULK, "two samples are not 30 s of absorption"


# -- absorption --------------------------------------------------------
def test_absorption_completes_on_tail_current():
    tracker = make_tracker(absorption_hold_s=900.0, tail_current_fraction=0.02)
    # 30 A at the plateau is above the 8 A tail — not done yet.
    end = feed(tracker, seconds=1800, voltage=BULK, charge=30.0)
    assert tracker.absorption_complete_today is False
    # Drop to 6 A and hold past the 15 min window.
    feed(tracker, seconds=1000, voltage=BULK, charge=6.0, start=end + 5)
    assert tracker.absorption_complete_today is True
    assert tracker.soc_percent == 100.0, "completion re-zeroes the counter"
    assert tracker.calibrated is True


def test_unobserved_time_does_not_count_toward_the_tail_hold():
    """Seen live: the collector went quiet a few minutes into a tail hold and
    came back six minutes later, and the first sample after the gap completed
    the hold and re-zeroed the counter. Only watched time at the tail is
    evidence that the bank is full."""
    tracker = make_tracker(absorption_hold_s=900.0, tail_current_fraction=0.02)
    end = feed(tracker, seconds=1800, voltage=BULK, charge=30.0)
    end = feed(tracker, seconds=300, voltage=BULK, charge=6.0, start=end + 5)
    end = feed(tracker, seconds=60, voltage=BULK, charge=6.0, start=end + 720)
    assert tracker.absorption_complete_today is False, "6 watched minutes, not 15"
    feed(tracker, seconds=600, voltage=BULK, charge=6.0, start=end + 5)
    assert tracker.absorption_complete_today is True


def test_absorption_does_not_complete_below_plateau():
    """Observed failure mode: current is low but voltage never holds."""
    tracker = make_tracker()
    feed(tracker, seconds=7200, voltage=54.5, charge=5.0)
    assert tracker.absorption_complete_today is False
    assert tracker.calibrated is False


def test_float_transition_also_completes():
    """Cloud can interrupt the taper; a genuine float — low current — counts."""
    tracker = make_tracker(absorption_hold_s=900.0)
    end = feed(tracker, seconds=600, voltage=BULK, charge=25.0)
    assert tracker.absorption_complete_today is False
    feed(tracker, seconds=1000, voltage=FLOAT, charge=4.0, start=end + 5)
    assert tracker.absorption_complete_today is True


def test_float_sag_under_load_does_not_complete():
    """Regression.

    Voltage sagged through the float band for ~2.5 min during a load-driven
    oscillation while the bank was still swallowing 20 A, and the old
    voltage-only fallback latched a false completion.
    """
    tracker = make_tracker(absorption_hold_s=900.0)
    end = feed(tracker, seconds=1200, voltage=BULK, charge=25.0)
    assert tracker.absorption_complete_today is False
    feed(tracker, seconds=180, voltage=FLOAT, charge=20.0, start=end + 5)
    assert tracker.absorption_complete_today is False


def test_oscillating_between_plateaus_still_completes():
    """Absorption <-> float swings at tail current must not reset the hold."""
    tracker = make_tracker(absorption_hold_s=900.0)
    now = feed(tracker, seconds=120, voltage=BULK, charge=25.0)
    now = feed(tracker, seconds=500, voltage=BULK, charge=5.0, start=now + 5)
    assert tracker.absorption_complete_today is False
    now = feed(tracker, seconds=200, voltage=FLOAT, charge=5.0, start=now + 5)
    feed(tracker, seconds=400, voltage=BULK, charge=5.0, start=now + 5)
    assert tracker.absorption_complete_today is True


def test_brief_sag_below_both_plateaus_is_credited_back():
    """Contract reversed, because the old premise was wrong.

    This used to assert that any drop off the plateau restarts the hold, on the
    reasoning that "dropping off the plateau entirely means the bank was not
    full". Traces say otherwise: with a large load running off surplus, the bus
    leaves the setpoint for one to five minutes at a time all day, because the
    load is taking what the array makes. That is a statement about the load,
    not about the bank — and treating it as a reset starves
    days_since_absorption and locks that same load out. A sag shorter than
    PLATEAU_BREAK_TOLERANCE_S is now credited back; a sustained one still
    resets, which test_sustained_off_plateau_still_resets_the_tail_hold covers.
    """
    tracker = make_tracker(absorption_hold_s=900.0)
    now = feed(tracker, seconds=800, voltage=BULK, charge=5.0)
    assert tracker.absorption_complete_today is False
    now = feed(tracker, seconds=120, voltage=52.0, charge=5.0, start=now + 5)
    feed(tracker, seconds=600, voltage=BULK, charge=5.0, start=now + 5)
    assert tracker.absorption_complete_today is True, "120 s sag is not a reset"


def test_brief_spike_does_not_break_the_tail_hold():
    """Regression.

    The bank sat at a 1-5 A mean for over three hours at the plateau, but brief
    spikes to 9-26 A landed in nearly every five-minute window. Requiring an
    unbroken run reset the timer constantly and absorption never latched.
    """
    tracker = make_tracker(absorption_hold_s=900.0)
    now = feed(tracker, seconds=600, voltage=BULK, charge=5.0)
    now = feed(tracker, seconds=30, voltage=BULK, charge=20.0, start=now + 5)
    feed(tracker, seconds=600, voltage=BULK, charge=5.0, start=now + 5)
    assert tracker.absorption_complete_today is True


def test_sustained_rise_does_break_the_tail_hold():
    """A long excursion means the bank really is accepting current again."""
    tracker = make_tracker(absorption_hold_s=900.0)
    now = feed(tracker, seconds=600, voltage=BULK, charge=5.0)
    now = feed(tracker, seconds=120, voltage=BULK, charge=20.0, start=now + 5)
    feed(tracker, seconds=600, voltage=BULK, charge=5.0, start=now + 5)
    assert tracker.absorption_complete_today is False, "hold should restart"


def test_bulk_ramp_through_the_float_band_is_not_float():
    """Regression.

    The array is current-limited on the morning ramp, so the bank crawls up
    through the float band instead of crossing it. It sat inside for thirteen
    minutes while accepting 21-36 A and reported Float the whole time — and a
    load controller that starts on Float would open a session into a bank
    still taking 28 A.
    """
    tracker = make_tracker()
    feed(tracker, seconds=780, voltage=FLOAT, charge=30.0)
    assert tracker.stage == STAGE_BULK
    assert tracker.voltage_pinned is False, "a ramping bank has no surplus"


def test_float_needs_absorption_first():
    """A charger only ever floats after it has absorbed."""
    tracker = make_tracker()
    feed(tracker, seconds=600, voltage=FLOAT, charge=2.0)
    assert tracker.stage == STAGE_BULK, "tail current alone is not enough"


def test_genuine_float_after_absorption_is_reported():
    tracker = make_tracker()
    now = feed(tracker, seconds=600, voltage=BULK, charge=25.0)
    assert tracker.stage == STAGE_ABSORPTION
    feed(tracker, seconds=120, voltage=FLOAT, charge=4.0, start=now + 5)
    assert tracker.stage == STAGE_FLOAT


def test_established_float_survives_a_current_spike():
    """The entry tests must not become exit tests.

    Once float is established, leaving it is decided by voltage alone. If a
    load-step spike could knock the stage out, it would also yank the plateau
    out from under the absorption tail hold — which has its own, deliberately
    longer TAIL_BREAK_TOLERANCE_S for exactly these spikes.
    """
    tracker = make_tracker(absorption_hold_s=900.0)
    now = feed(tracker, seconds=300, voltage=BULK, charge=25.0)
    now = feed(tracker, seconds=300, voltage=FLOAT, charge=4.0, start=now + 5)
    assert tracker.stage == STAGE_FLOAT

    now = feed(tracker, seconds=60, voltage=FLOAT, charge=20.0, start=now + 5)
    assert tracker.stage == STAGE_FLOAT, "a 60 s spike is not the end of float"

    feed(tracker, seconds=700, voltage=FLOAT, charge=4.0, start=now + 5)
    assert tracker.absorption_complete_today is True, "the tail hold survived"


def test_float_alone_does_not_complete():
    """Float without having reached the bulk plateau first proves nothing."""
    tracker = make_tracker()
    feed(tracker, seconds=3600, voltage=FLOAT, charge=4.0)
    assert tracker.absorption_complete_today is False


# -- absorption must survive a choppy plateau --------------------------
def test_brief_off_plateau_excursions_do_not_reset_the_tail_hold():
    """Reproduces a lockout seen under a large surplus-driven load.

    With the load running, the committed stage bounced off the plateau every
    one to five minutes for six hours. Each excursion used to wipe the tail
    hold outright, so the 15-minute latch never matured, the day ended
    "unabsorbed" with over an hour at the setpoint on the clock, and two such
    days in a row locked the load out of a nearly full bank.
    """
    tracker = make_tracker(absorption_hold_s=900.0)
    now = feed(tracker, seconds=300, voltage=BULK, charge=25.0)
    assert tracker.stage == STAGE_ABSORPTION

    # Six cycles of 150 s at tail then 60 s knocked off the plateau by the load
    # (plus 30 s of debounce coming back) — every excursion inside
    # PLATEAU_BREAK_TOLERANCE_S. Total real plateau-at-tail time > 15 min.
    for _ in range(6):
        now = feed(tracker, seconds=150, voltage=BULK, charge=4.0, start=now + 5)
        now = feed(tracker, seconds=60, voltage=52.0, charge=30.0, start=now + 5)
    now = feed(tracker, seconds=150, voltage=BULK, charge=4.0, start=now + 5)

    assert tracker.absorption_complete_today is True, "the hold survived the chop"
    assert tracker.days_since_absorption == 0


def test_sustained_off_plateau_still_resets_the_tail_hold():
    """The tolerance is for chop, not for a bank that genuinely came off."""
    tracker = make_tracker(absorption_hold_s=900.0)
    now = feed(tracker, seconds=800, voltage=BULK, charge=4.0)
    assert tracker.absorption_complete_today is False, "not yet 15 min"

    # Longer than PLATEAU_BREAK_TOLERANCE_S: the accumulated hold is discarded.
    now = feed(tracker, seconds=300, voltage=52.0, charge=30.0, start=now + 5)
    now = feed(tracker, seconds=300, voltage=BULK, charge=4.0, start=now + 5)
    assert tracker.absorption_complete_today is False, "hold restarted from zero"

    feed(tracker, seconds=700, voltage=BULK, charge=4.0, start=now + 5)
    assert tracker.absorption_complete_today is True


def test_time_at_setpoint_satisfies_the_day_without_recalibrating():
    """Path two: 2 h voltage-limited is an absorption even with no tail hold.

    The bank never gets near tail current here — a large load is taking
    everything the array makes — but it spent two hours pinned at the setpoint, which is
    what the day counter is actually asking about.
    """
    tracker = make_tracker(absorption_satisfied_s=7200.0)
    feed(tracker, seconds=7300, voltage=BULK, charge=25.0)

    assert tracker.absorption_complete_today is True, "the day is satisfied"
    assert tracker.days_since_absorption == 0, "no lockout tomorrow"
    assert tracker.calibrated is False, "time at the setpoint is not proof of full"
    assert tracker.soc_percent is not None and tracker.soc_percent < 100.0


def test_tail_hold_still_recalibrates_after_the_day_is_satisfied():
    """The satisfied latch must not swallow the counter re-zero.

    Both facts used to share one flag, so whichever fired first ended the
    check for the day — and the weaker one firing first would have cost the
    daily SOC calibration, which is the more valuable of the two.
    """
    tracker = make_tracker(absorption_hold_s=900.0, absorption_satisfied_s=7200.0)
    now = feed(tracker, seconds=7300, voltage=BULK, charge=25.0)
    assert tracker.absorption_complete_today is True
    assert tracker.calibrated is False

    feed(tracker, seconds=1000, voltage=BULK, charge=4.0, start=now + 5)
    assert tracker.calibrated is True, "the tail hold still earns the re-zero"
    assert tracker.soc_percent == 100.0


def test_satisfied_day_survives_a_restart():
    """Old stored state has no recalibrated_today: fall back to the old flag."""
    tracker = make_tracker()
    feed(tracker, seconds=1200, voltage=BULK, charge=5.0)
    stored = tracker.as_dict()
    assert stored["absorption_done_today"] is True
    assert stored["recalibrated_today"] is True

    revived = make_tracker()
    revived.restore({k: v for k, v in stored.items() if k != "recalibrated_today"})
    assert revived.absorption_complete_today is True
    assert revived.days_since_absorption == 0


# -- daily bookkeeping -------------------------------------------------
def test_missed_days_counter():
    tracker = make_tracker()
    day = DAY
    now = feed(tracker, seconds=1200, voltage=BULK, charge=5.0, day=day)
    assert tracker.absorption_complete_today is True

    for offset in (1, 2):
        day = DAY + timedelta(days=offset)
        now = feed(tracker, seconds=600, voltage=52.0, charge=30.0,
                   start=now + 5, day=day)
    assert tracker.days_since_absorption == 1, "one full day has ended unabsorbed"

    day = DAY + timedelta(days=3)
    feed(tracker, seconds=600, voltage=52.0, charge=30.0, start=now + 5, day=day)
    assert tracker.days_since_absorption == 2, "two full days missed"


def test_day_rollover_resets_daily_latches():
    tracker = make_tracker()
    now = feed(tracker, seconds=1200, voltage=BULK, charge=5.0)
    assert tracker.absorption_complete_today is True
    assert tracker.absorption_minutes_today > 0

    # A few seconds of carryover is expected: the stage debounce means
    # absorption isn't abandoned the instant voltage moves. Immaterial in
    # practice, since at local midnight the bank is discharging, not absorbing.
    feed(tracker, seconds=60, voltage=52.0, charge=30.0, start=now + 5,
         day=DAY + timedelta(days=1))
    assert tracker.absorption_complete_today is False
    assert tracker.absorption_minutes_today < 1.0
    assert tracker.soc_percent == 100.0, "charge carries over; only latches reset"


# -- persistence and config -------------------------------------------
def test_restore_round_trip():
    tracker = make_tracker()
    feed(tracker, seconds=1200, voltage=BULK, charge=5.0)
    saved = tracker.as_dict()

    restored = BatteryTracker(BatteryConfig(capacity_ah=400.0))
    restored.restore(saved)
    assert restored.soc_percent == tracker.soc_percent
    assert restored.absorption_complete_today is True
    assert restored.calibrated is True
    assert restored.needs_seed is False
    assert restored.last_calibrated == DAY
    assert restored.last_calibration_error_ah == tracker.last_calibration_error_ah


def test_pending_overshoot_survives_a_restart():
    tracker = make_tracker()
    feed(tracker, seconds=36000, voltage=52.0, charge=40.0)
    restored = BatteryTracker(BatteryConfig(capacity_ah=400.0))
    restored.restore(tracker.as_dict())
    assert restored.overshoot_ah == tracker.overshoot_ah > 0


def test_restore_of_state_from_before_the_ceiling():
    tracker = make_tracker()
    feed(tracker, seconds=1000, voltage=BULK, charge=6.0)
    stored = tracker.as_dict()
    for key in ("overshoot_ah", "last_calibrated", "last_calibration_error_ah"):
        del stored[key]
    revived = BatteryTracker(BatteryConfig(capacity_ah=400.0))
    revived.restore(stored)
    assert revived.overshoot_ah == 0.0
    assert revived.last_calibrated is None
    assert revived.last_calibration_error_ah is None
    assert revived.calibrated is True


def test_restore_does_not_integrate_across_downtime():
    tracker = make_tracker()
    feed(tracker, seconds=600, voltage=52.0, charge=40.0)
    restored = BatteryTracker(BatteryConfig(capacity_ah=400.0, charge_efficiency=0.9))
    restored.restore(tracker.as_dict())
    before = restored.amp_hours
    # First sample after a restart lands at an arbitrary monotonic value.
    restored.update(voltage=52.0, charge_current=40.0, discharge_current=0.0,
                    pv_power=None, ac_output_power=None,
                    bulk_setpoint=BULK, float_setpoint=FLOAT,
                    now_monotonic=99999.0, now_local_date=DAY)
    assert restored.amp_hours == before


def test_configure_rescales_on_capacity_change():
    tracker = make_tracker()          # 400 Ah, seeded to 50% = 200 Ah
    tracker.configure(BatteryConfig(capacity_ah=600.0, charge_efficiency=0.9))
    assert tracker.soc_percent == 50.0, "percentage is what carries, not amp-hours"
    assert tracker.amp_hours == 300.0


def test_tail_current_scales_with_capacity():
    assert BatteryConfig(capacity_ah=400.0).tail_current_a == 8.0
    assert BatteryConfig(capacity_ah=200.0).tail_current_a == 4.0


# -- temperature-derated usable charge ---------------------------------

def test_capacity_factor_hits_the_table_points():
    assert battery.capacity_factor(25.0) == 1.0
    assert battery.capacity_factor(10.0) == 0.90
    assert battery.capacity_factor(0.0) == 0.83
    assert battery.capacity_factor(-20.0) == 0.50


def test_capacity_factor_interpolates_between_points():
    assert abs(battery.capacity_factor(15.0) - 0.94) < 1e-9


def test_capacity_factor_never_credits_more_than_rated_when_warm():
    assert battery.capacity_factor(40.0) == 1.0


def test_capacity_factor_holds_its_coldest_value_below_the_table():
    assert battery.capacity_factor(-35.0) == 0.50


def test_usable_soc_matches_counted_at_rated_temperature():
    tracker = make_tracker()  # seeded at 50 %
    assert tracker.usable_soc_percent(25.0) == 50.0
    assert tracker.usable_amp_hours(25.0) == 200.0


def test_cold_takes_the_unreachable_charge_off_the_bottom():
    tracker = make_tracker()
    tracker.seed_percent(40.0)  # 160 Ah stored
    # 5 C -> 85 % of 400 Ah reachable, so the bottom 60 Ah is out of reach.
    assert tracker.usable_amp_hours(5.0) == 100.0
    assert tracker.usable_soc_percent(5.0) == round(100 / 340 * 100, 1)


def test_full_bank_still_reads_full_when_cold():
    tracker = make_tracker()
    tracker.seed_percent(100.0)
    assert tracker.usable_soc_percent(0.0) == 100.0


def test_usable_soc_floors_at_zero():
    tracker = make_tracker()
    tracker.seed_percent(10.0)  # 40 Ah, but -10 C puts the bottom 120 Ah out of reach
    assert tracker.usable_amp_hours(-10.0) == 0.0
    assert tracker.usable_soc_percent(-10.0) == 0.0


def test_usable_soc_is_unknown_without_a_temperature():
    tracker = make_tracker()
    assert tracker.usable_soc_percent(None) is None
    assert tracker.usable_amp_hours(None) is None


def test_usable_soc_is_unknown_before_the_counter_has_a_value():
    tracker = BatteryTracker(BatteryConfig())
    assert tracker.usable_soc_percent(20.0) is None


def test_usable_soc_leaves_the_counted_soc_alone():
    tracker = make_tracker()
    tracker.usable_soc_percent(0.0)
    assert tracker.soc_percent == 50.0


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_") or not callable(fn):
            continue
        try:
            fn()
            print(f"  ok   {name}")
        except AssertionError as err:
            failures += 1
            print(f"  FAIL {name}: {err}")
    print(f"\n{failures} failure(s)")
    sys.exit(1 if failures else 0)
