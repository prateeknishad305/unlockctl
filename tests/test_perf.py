"""Tests for the performance difference report and the simulations.

The simulations are the interesting ones: they run a whole profile
against a fake machine and check that the machine really ends up with
more performance than it started with.
"""

from __future__ import annotations

import tempfile
import unittest

from unlockctl import perf, profiles, simulate
from tests.helpers import make_ctx


class SimulationTest(unittest.TestCase):
    def test_every_simulated_chip_behaves_as_expected(self) -> None:
        results = simulate.run_all()
        failures = [r for r in results if not r["ok"]]
        self.assertEqual(failures, [], "simulated chips misbehaved: {0}".format(failures))
        self.assertGreaterEqual(len(results), 11)

    def test_every_gaming_machine_behaves_as_expected(self) -> None:
        results = simulate.run_gaming_all()
        failures = [r for r in results if not r["ok"]]
        self.assertEqual(
            failures, [], "gaming machines misbehaved: {0}".format(failures)
        )
        self.assertGreaterEqual(len(results), 4)

    def test_the_gaming_machines_are_not_all_the_same(self) -> None:
        results = simulate.run_gaming_all()
        platforms = {result["before"]["platform"] for result in results}
        self.assertIn("linux", platforms)
        self.assertIn("windows", platforms)

    def test_the_dead_core_machines_really_recover(self) -> None:
        results = simulate.run_gaming_all()
        gained = [
            result["difference"]["threads_gained"]
            for result in results
            if result["difference"]["threads_gained"]
        ]
        self.assertTrue(gained, "no gaming machine gained a single thread")


class PerformanceTest(unittest.TestCase):
    def _machine(self, **kwargs):
        return simulate.FakeMachine(**kwargs)

    def test_the_envelope_counts_the_usable_cores(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            chip = simulate.GAMING_CHIPS[0]
            simulate.build_gaming_root(tmp, chip)
            machine = self._machine(gpu=chip["nvidia"])
            ctx = make_ctx(root=tmp, runner=machine)
            envelope = perf.envelope(ctx)

        self.assertEqual(envelope["cores"]["visible"], 7)
        self.assertEqual(envelope["cores"]["threads"], 14)
        self.assertEqual(envelope["offline_cpus"], 2)

    def test_the_difference_reports_the_threads_that_came_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            chip = simulate.GAMING_CHIPS[0]
            simulate.build_gaming_root(tmp, chip)
            machine = self._machine(gpu=chip["nvidia"])
            ctx = make_ctx(root=tmp, runner=machine)

            before = perf.envelope(ctx)
            for _name, step in profiles.steps_for("gaming", "linux"):
                step(ctx)
            after = perf.envelope(ctx)

        diff = perf.difference(before, after)
        self.assertEqual(diff["threads_gained"], 2)
        self.assertEqual(diff["cores_gained"], 1)
        self.assertEqual(diff["offline_cpus_recovered"], 2)
        self.assertAlmostEqual(diff["gpu_power_gained_watts"], 70.0)
        self.assertTrue(diff["cpu_perf_unlocked"])

    def test_the_report_reads_out_the_difference(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            chip = simulate.GAMING_CHIPS[0]
            simulate.build_gaming_root(tmp, chip)
            machine = self._machine(gpu=chip["nvidia"])
            ctx = make_ctx(root=tmp, runner=machine)

            before = perf.envelope(ctx)
            for _name, step in profiles.steps_for("gaming", "linux"):
                step(ctx)
            after = perf.envelope(ctx)

        text = perf.render(before, after)
        self.assertIn("Performance difference", text)
        self.assertIn("threads", text)
        self.assertIn("gpu power", text)


if __name__ == "__main__":
    unittest.main()
