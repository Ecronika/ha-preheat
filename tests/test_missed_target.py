"""Regression tests: runs that miss the target must teach the model a longer heat-up,
deadtime falls back to the profile, and only a high loss factor raises a repair issue."""
import sys
import os
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch, AsyncMock

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import types
if "homeassistant" not in sys.modules:
    ha = types.ModuleType("homeassistant")
    ha.__path__ = []
    sys.modules["homeassistant"] = ha
    sys.modules["homeassistant.core"] = MagicMock()
    sys.modules["homeassistant.config_entries"] = MagicMock()
    sys.modules["homeassistant.const"] = MagicMock()
    sys.modules["homeassistant.util"] = MagicMock()
    mock_dt = MagicMock()
    mock_dt.utcnow.side_effect = lambda: datetime.now(timezone.utc)
    sys.modules["homeassistant.util.dt"] = mock_dt
    sys.modules["homeassistant.helpers"] = MagicMock()
    sys.modules["homeassistant.helpers.event"] = MagicMock()
    sys.modules["homeassistant.helpers.storage"] = MagicMock()
    sys.modules["homeassistant.helpers.issue_registry"] = MagicMock()
    sys.modules["homeassistant.exceptions"] = MagicMock()

if "homeassistant.helpers.update_coordinator" not in sys.modules:
    class MockDataUpdateCoordinator:
        def __init__(self, hass, logger, name, update_interval, **kwargs):
            self.hass = hass
            self.data = None
        async def async_refresh(self): pass
        def __class_getitem__(cls, item): return cls

    mock_duc_mod = MagicMock()
    mock_duc_mod.DataUpdateCoordinator = MockDataUpdateCoordinator
    sys.modules["homeassistant.helpers.update_coordinator"] = mock_duc_mod

from custom_components.preheat.coordinator import PreheatingCoordinator
from custom_components.preheat.diagnostics import DiagnosticsManager
from custom_components.preheat.physics import ThermalPhysics, ThermalModelData
from custom_components.preheat.const import (
    CONF_HEATING_PROFILE,
    HEATING_PROFILES,
    PROFILE_RADIATOR_NEW,
)

RADIATOR = HEATING_PROFILES[PROFILE_RADIATOR_NEW]


def make_coordinator():
    hass = MagicMock()
    entry = MagicMock()
    entry.entry_id = "zone"
    entry.title = "Office"
    entry.options = {CONF_HEATING_PROFILE: PROFILE_RADIATOR_NEW}
    entry.data = {}
    with patch.object(PreheatingCoordinator, "_setup_listeners"):
        coord = PreheatingCoordinator(hass, entry)
    coord._store = MagicMock()
    coord._store.async_save = AsyncMock()
    return coord


def issue_state_physics():
    """Model state as reported in the issue (mass at profile min, deadtime 0, many samples)."""
    return ThermalPhysics(
        data=ThermalModelData(mass_factor=10.0, loss_factor=2.75, sample_count=50, deadtime=0.0),
        profile_data=RADIATOR,
    )


class TestExtrapolation(unittest.TestCase):

    def setUp(self):
        self.coord = make_coordinator()
        self.coord.physics = MagicMock(deadtime=15.0)

    def test_linear_after_deadtime(self):
        dur, rise = self.coord._extrapolate_missed_run(90.0, 2.0, 3.0)
        self.assertAlmostEqual(rise, 3.0)
        self.assertAlmostEqual(dur, 15 + 75 * 1.5)

    def test_factor_is_capped(self):
        dur, rise = self.coord._extrapolate_missed_run(60.0, 0.4, 3.0)
        self.assertAlmostEqual(rise, 1.6)
        self.assertAlmostEqual(dur, 15 + 45 * 4)

    def test_too_small_rise_is_not_extrapolated(self):
        self.assertEqual(self.coord._extrapolate_missed_run(60.0, 0.2, 3.0), (60.0, 0.2))

    def test_overshoot_is_not_extrapolated(self):
        self.assertEqual(self.coord._extrapolate_missed_run(60.0, 2.0, 1.5), (60.0, 2.0))

    def test_run_shorter_than_deadtime(self):
        dur, rise = self.coord._extrapolate_missed_run(10.0, 0.5, 1.0)
        self.assertAlmostEqual(dur, 10.0)  # all of it treated as deadtime, nothing to scale
        self.assertAlmostEqual(rise, 1.0)


class TestIssueScenarioConverges(unittest.TestCase):
    """Room needs 15 min deadtime + 62 min/K, 2 K rise at 16 K outdoor delta.

    The issue's model predicts ~59 min and misses the target every day. Learning from the
    achieved rise kept the error ~0; with extrapolation the prediction must converge."""

    TRUE_DEAD, TRUE_RATE, RISE, DOUT = 15.0, 62.0, 2.0, 16.0

    def _simulate(self, days):
        coord = make_coordinator()
        physics = issue_state_physics()
        coord.physics = physics
        true_time = self.TRUE_DEAD + self.TRUE_RATE * self.RISE
        for _ in range(days):
            run = physics.calculate_duration(self.RISE, self.DOUT)
            if run >= true_time:
                dur, rise = true_time, self.RISE
            else:
                achieved = (run - self.TRUE_DEAD) / self.TRUE_RATE
                dur, rise = coord._extrapolate_missed_run(run, achieved, self.RISE)
            physics.update_model(dur, rise, self.DOUT, 80.0)
        return physics.calculate_duration(self.RISE, self.DOUT), true_time

    def test_deadtime_restored_from_profile(self):
        self.assertEqual(issue_state_physics().deadtime, RADIATOR["deadtime"])

    def test_prediction_converges_to_real_heat_up_time(self):
        predicted, true_time = self._simulate(10)
        self.assertGreater(predicted, 0.95 * true_time)
        self.assertLess(predicted, 1.05 * true_time)


class TestDeadtimeFallback(unittest.TestCase):

    def test_learned_deadtime_is_kept(self):
        p = ThermalPhysics(ThermalModelData(20.0, 3.0, 50, 0.0, 22.5), RADIATOR)
        self.assertEqual(p.deadtime, 22.5)

    def test_without_profile_zero_stays(self):
        p = ThermalPhysics(ThermalModelData(20.0, 3.0, 50, 0.0, 0.0))
        self.assertEqual(p.deadtime, 0.0)


class TestLossRailing(unittest.TestCase):

    def _issue_for(self, loss):
        import asyncio
        manager = DiagnosticsManager(MagicMock(), MagicMock(entry_id="zone", title="Office"), MagicMock())
        manager._create_issue = MagicMock()
        manager._delete_issue = MagicMock()
        physics = ThermalPhysics(ThermalModelData(200.0, loss, 10, 0.0, 15.0), RADIATOR)
        asyncio.run(manager._diag_physics({}, physics, None, {"limit_exceeded": False}))
        return [c.args[0] for c in manager._create_issue.call_args_list]

    def test_no_loss_and_high_mass_are_normal(self):
        self.assertEqual(self._issue_for(0.0), [])

    def test_high_loss_warns(self):
        self.assertEqual(self._issue_for(20.0), ["physics_railing_loss"])
