"""The temperature integral term survives restarts and sensor/USB dropouts, within an age limit."""
import json
import os
import tempfile
import unittest
from dataclasses import asdict

from _reconciler import ReconcilerConfig, ReconcilerTune, load_state, save_state, state_snapshot
from test_fallback import CONFIG, Farm
from test_fallback import TUNE as FALLBACK_TUNE

# the live tuning: PI with a working integral term
TUNE = ReconcilerTune(**{**asdict(FALLBACK_TUNE), 'peltier_Kp': 250.0, 'peltier_Ki': 0.6, 'aw_limit': 1023.0,
                         'temp_deadband': 0.2})


class ResumeTests(unittest.TestCase):
    def settled(self):
        farm = Farm(tune=TUNE)
        for _ in range(12 * 60):  # an hour slightly below target: the integral term builds up
            farm.step(19.0, 15.0)
        self.assertGreater(farm.state.integral_temp, 0)
        return farm

    def test_reset_keeps_integral(self):
        farm = self.settled()
        integral = farm.state.integral_temp
        farm.state = farm.state.reset()  # sensor timeout / USB reconnect
        self.assertEqual(farm.state.integral_temp, integral)
        self.assertIsNone(farm.state.filt_temp)
        self.assertEqual(farm.state.temp_ema, [])

    def test_integral_ages_out(self):
        config = ReconcilerConfig(**{**asdict(CONFIG), 'resume_max_age_s': 600.0})
        farm = Farm(config, TUNE)
        for _ in range(12 * 30):
            farm.step(19.0, 15.0)
        integral = farm.state.integral_temp
        farm.state = farm.state.reset()
        farm.step(19.0, 15.0, dt=300)  # 5 min gap: kept (and keeps integrating)
        self.assertGreaterEqual(farm.state.integral_temp, integral)
        farm.state = farm.state.reset()
        farm.step(20.0, 15.0, dt=601)  # longer than resume_max_age_s: starts over
        self.assertEqual(farm.state.integral_temp, 0.0)

    def test_no_temperature_keeps_integral(self):
        config = ReconcilerConfig(**{**asdict(CONFIG), 'inner_hold_s': 0.0, 'fallback_max_s': 0.0})
        farm = Farm(config, TUNE)
        for _ in range(12 * 30):
            farm.step(19.0, 15.0)
        integral = farm.state.integral_temp
        self.assertEqual(farm.step(None, 15.0).peltier_level, 0)  # Peltier off while blind
        self.assertEqual(farm.state.integral_temp, integral)

    def test_saved_and_restored_across_restart(self):
        farm = self.settled()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, 'state.json')
        save_state(state_snapshot(farm.state, TUNE), path)
        self.assertEqual(os.listdir(tmp.name), ['state.json'])  # atomic write, no temp file left

        restored = load_state(path, TUNE)
        self.assertAlmostEqual(restored.integral_temp, farm.state.integral_temp)
        self.assertEqual(restored.integral_at, farm.state.integral_at)
        self.assertEqual(restored.estimator.bias, farm.state.estimator.bias)
        self.assertIsNone(restored.filt_temp)

        # Ki changed in tune.json meanwhile: the integral term's output is what carries over
        doubled = ReconcilerTune(**{**asdict(TUNE), 'peltier_Ki': TUNE.peltier_Ki * 2})
        self.assertAlmostEqual(load_state(path, doubled).integral_temp * doubled.peltier_Ki,
                               farm.state.integral_temp * TUNE.peltier_Ki)

        # the restarted controller picks up close to the old output instead of from zero
        later = Farm(tune=TUNE)
        later.now = farm.now + 60
        later.state = restored
        before = farm.step(19.0, 15.0).peltier_level
        self.assertAlmostEqual(later.step(19.0, 15.0).peltier_level, before, delta=40)

    def test_missing_or_bad_file_starts_fresh(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, 'state.json')
        self.assertEqual(load_state(path, TUNE).integral_temp, 0.0)
        for content in ('{broken', '[]', json.dumps({'i_temp_output': 'x'}), json.dumps({'estimator': {'bias': 'x', 'nope': 1}})):
            with open(path, 'w') as f:
                f.write(content)
            state = load_state(path, TUNE)
            self.assertEqual(state.integral_temp, 0.0, content)

    def test_restored_output_clamped_to_aw_limit(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, 'state.json')
        with open(path, 'w') as f:
            json.dump({'i_temp_output': 1e9, 'integral_at': 1.0}, f)
        state = load_state(path, TUNE)
        self.assertLessEqual(state.integral_temp * TUNE.peltier_Ki, TUNE.aw_limit)

    def test_config_validation(self):
        with self.assertRaises(ValueError):
            ReconcilerConfig(resume_max_age_s=-1)


if __name__ == '__main__':
    unittest.main()
