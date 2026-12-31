"""Heat-up fit (reference values, unknown outdoor deltas) and storage of the heat-ups."""
import asyncio
import json
import pathlib
import random
import subprocess
import sys
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from custom_components.preheat.const import CONF_HEATING_PROFILE, HEATING_PROFILES, PROFILE_RADIATOR_NEW
from custom_components.preheat.coordinator import PreheatingCoordinator
from custom_components.preheat.heatup_fit import fit_heatup

MODULE = pathlib.Path(__file__).parents[1] / "custom_components/preheat/heatup_fit.py"
SMALL_RISES = [(130, 0.7, 14), (160, 0.8, 16), (205, 1.0, 12), (110, 0.5, 18)]
MIXED_RISES = [(90, 2.0, 5), (150, 2.0, 20), (120, 3.0, 8), (200, 3.5, 25), (75, 1.0, 12)]


class TestFitHeatup(unittest.TestCase):

    def assertFit(self, samples, mass, loss):
        got = fit_heatup(samples, 30)
        self.assertAlmostEqual(got[0], mass, places=3)
        self.assertAlmostEqual(got[1], loss, places=3)

    def test_reference_values(self):
        self.assertFit(SMALL_RISES, 163.064, 0.0)
        self.assertFit(MIXED_RISES, 35.389, 1.178)

    def test_unknown_outdoor_uses_median_of_known(self):
        gap = [*MIXED_RISES, (100, 2.0, None)]
        self.assertEqual(fit_heatup(gap, 30), fit_heatup([*MIXED_RISES, (100, 2.0, 12)], 30))

    def test_all_outdoor_unknown_gives_no_loss(self):
        mass, loss = fit_heatup([(130, 1.0, None), (230, 2.0, None), (330, 3.0, None)], 30)
        self.assertAlmostEqual(mass, 100.0)
        self.assertEqual(loss, 0.0)

    def test_result_stays_within_limits(self):
        rng = random.Random(1)
        for _ in range(2000):
            samples = [(rng.uniform(0, 900), rng.uniform(0.3, 5), rng.choice([None, rng.uniform(0, 40)]))
                       for _ in range(rng.randint(1, 14))]
            mass, loss = fit_heatup(samples, rng.uniform(0, 120))
            self.assertTrue(1 <= mass <= 480 and 0 <= loss <= 50, samples)

    def test_heatups_shorter_than_deadtime(self):
        self.assertEqual(fit_heatup([(10, 1.0, 10)] * 3, 30), (1.0, 0.0))

    def test_module_loads_without_home_assistant(self):
        subprocess.run([sys.executable, "-I", "-c", f"import runpy; runpy.run_path({str(MODULE)!r})"], check=True)


class TestHeatupStorage(unittest.TestCase):

    # As written by v2.12.4 (no heatup_samples)
    STORED = {
        "schema_version": 1, "physics_version": 2, "model_mass_factor": 38.5, "model_loss_factor": 6.2,
        "sample_count": 27, "avg_error": 12.5, "last_comfort_setpoint": 21.5,
        "arrival_history_v2": {
            "999": {"0": [["2026-11-02", 420], ["2026-11-09", 425]]},
            "888": {"0": [{"date": "2026-11-09", "minutes": 1020, "weight": 1.0}]},
        },
    }

    def _load(self, stored):
        entry = MagicMock(entry_id="zone", title="Office", data={},
                          options={CONF_HEATING_PROFILE: PROFILE_RADIATOR_NEW})
        with patch.object(PreheatingCoordinator, "_setup_listeners"):
            coord = PreheatingCoordinator(MagicMock(), entry)
        coord._store = MagicMock(async_load=AsyncMock(return_value=json.loads(json.dumps(stored))),
                                 async_save=AsyncMock())
        with patch("custom_components.preheat.planner.dt_util") as clock:  # history is pruned by age on load
            clock.now.return_value = clock.utcnow.return_value = datetime(2026, 11, 12, tzinfo=timezone.utc)
            asyncio.run(coord.async_load_data())
        return coord

    def test_update_keeps_learned_values_and_schedules(self):
        coord = self._load(self.STORED)
        p = coord.physics
        self.assertEqual((p.mass_factor, p.loss_factor, p.sample_count, p.avg_error, p.heatup_samples),
                         (38.5, 6.2, 27, 12.5, []))
        saved = json.loads(json.dumps(coord._get_data_for_storage()))
        self.assertEqual({k: saved[k] for k in self.STORED}, self.STORED)

    def test_save_and_load_roundtrip(self):
        coord = self._load(self.STORED)
        for duration, rise, outdoor in SMALL_RISES:
            coord.physics.update_model(duration, rise, outdoor)
        coord.physics.update_model(150, 0.8, 11.0, outdoor_valid=False)
        restored = self._load(coord._get_data_for_storage()).physics
        self.assertEqual(restored.heatup_samples, [*SMALL_RISES, (150, 0.8, None)])
        self.assertEqual(restored.mass_factor, coord.physics.mass_factor)
        self.assertEqual(restored.loss_factor, coord.physics.loss_factor)

    def test_measured_deadtime_survives_restart(self):
        coord = self._load(self.STORED)
        coord.physics.deadtime = 52.0
        for sample in SMALL_RISES:
            coord.physics.update_model(*sample)
        restored = self._load(coord._get_data_for_storage()).physics
        self.assertEqual(restored.deadtime, 52.0)
        self.assertEqual(restored.calculate_duration(0.8, 15.0), coord.physics.calculate_duration(0.8, 15.0))

    def test_unmeasured_deadtime_uses_profile(self):
        profile_deadtime = HEATING_PROFILES[PROFILE_RADIATOR_NEW]["deadtime"]
        for stored in (self.STORED, {**self.STORED, "deadtime": 0.0}):
            self.assertEqual(self._load(stored).physics.deadtime, profile_deadtime)

    def test_damaged_entries_are_dropped(self):
        good = [[130, 0.7, 14.0], [160, 0.8, None]]
        bad = [None, 5, "abc", [], [1, 2], [1, 2, 3, 4], ["130", 0.7, 14], [130, None, 14], [130, 0.7, "x"],
               [-5, 0.7, 14], [130, 0.1, 14], [130, 0.7, -3], [True, 1, 1], {"a": 1, "b": 2, "c": 3}]
        coord = self._load({**self.STORED, "heatup_samples": [good[0], *bad, good[1]]})
        self.assertEqual(coord.physics.heatup_samples, [tuple(s) for s in good])
        self.assertEqual(coord.physics.mass_factor, 38.5)
        for broken in ("abc", 7, {"x": 1}, None):
            self.assertEqual(self._load({**self.STORED, "heatup_samples": broken}).physics.heatup_samples, [])
        # json.dumps/loads keeps NaN
        coord = self._load({**self.STORED, "heatup_samples": [[float("nan"), 1.0, 1.0]]})
        self.assertEqual(coord.physics.heatup_samples, [])
