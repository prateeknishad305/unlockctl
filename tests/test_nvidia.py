"""Tests for the NVIDIA backend using a fake nvidia-smi."""

from __future__ import annotations

import unittest

from unlockctl import nvidia
from tests.helpers import FakeRunner, make_ctx

BASE_CSV = (
    "0, NVIDIA GeForce RTX 3070, 150.00, 220.00, 220.00, 2100.00, Enabled\n"
    "1, NVIDIA GeForce RTX 3080, 320.00, 320.00, 320.00, 2400.00, Disabled\n"
)

THROTTLE_CSV = (
    "0, Active, Not Active, Not Active, Not Active\n"
    "1, Not Active, Not Active, Not Active, Not Active\n"
)

ENFORCED_CSV = "0, 220.00\n1, 320.00\n"

CLOCK_OUTPUT = """    Clocks
        Graphics                     : 1725 MHz
        Memory                       : 9501 MHz
        Applications Clocks
            Graphics                 : 300 MHz
            Memory                   : 405 MHz
        Default Applications Clocks
            Graphics                 : 2100 MHz
            Memory                   : 10500 MHz
        Max Clocks
            Graphics                 : 2100 MHz
            Memory                   : 10500 MHz
        Locked Clocks
            Graphics                 : 1200 MHz
            Memory                   : 8000 MHz
"""


def nvidia_responses(extra=None):
    responses = {
        ("nvidia-smi", "--query-gpu=index"): (0, "0\n1\n", ""),
        (
            "nvidia-smi",
            "--query-gpu=index,name,power.limit,power.default_limit,power.max_limit,"
            "clocks.max.sm,persistence_mode",
        ): (0, BASE_CSV, ""),
        ("nvidia-smi", "--query-gpu=index,enforced.power.limit"): (0, ENFORCED_CSV, ""),
        (
            "nvidia-smi",
            "--query-gpu=index,clocks_event_reasons.sw_power_cap,clocks_event_reasons."
            "sw_thermal_slowdown,clocks_event_reasons.hw_slowdown,"
            "clocks_event_reasons.applications_clocks_setting",
        ): (0, THROTTLE_CSV, ""),
    }
    for index in ("0", "1"):
        responses[("nvidia-smi", "-i", index, "-q", "-d", "CLOCK")] = (0, CLOCK_OUTPUT, "")
    if extra:
        responses.update(extra)
    return responses


class NvidiaQueryTest(unittest.TestCase):
    def test_query_parses_power_limits(self) -> None:
        ctx = make_ctx(runner=FakeRunner(nvidia_responses()))
        gpus = nvidia.query_gpus(ctx)
        self.assertEqual(len(gpus), 2)
        self.assertAlmostEqual(gpus[0]["power_limit_watts"], 150.0)
        self.assertAlmostEqual(gpus[0]["power_max_watts"], 220.0)
        self.assertTrue(gpus[0]["sw_power_cap"])
        self.assertFalse(gpus[1]["sw_power_cap"])

    def test_enforced_limit_is_merged_in(self) -> None:
        ctx = make_ctx(runner=FakeRunner(nvidia_responses()))
        gpus = nvidia.query_gpus(ctx)
        self.assertAlmostEqual(gpus[0]["enforced_power_limit_watts"], 220.0)

    def test_driver_without_enforced_limit_still_works(self) -> None:
        responses = nvidia_responses()
        del responses[("nvidia-smi", "--query-gpu=index,enforced.power.limit")]
        ctx = make_ctx(runner=FakeRunner(responses))
        gpus = nvidia.query_gpus(ctx)
        self.assertEqual(len(gpus), 2)
        self.assertIsNone(gpus[0]["enforced_power_limit_watts"])

    def test_clock_sections_are_parsed(self) -> None:
        sections = nvidia.parse_clock_sections(CLOCK_OUTPUT)
        self.assertEqual(sections["Applications Clocks"], {"Graphics": 300, "Memory": 405})
        self.assertEqual(
            sections["Default Applications Clocks"], {"Graphics": 2100, "Memory": 10500}
        )
        self.assertEqual(sections["Locked Clocks"], {"Graphics": 1200, "Memory": 8000})

    def test_clock_state_is_per_gpu(self) -> None:
        ctx = make_ctx(runner=FakeRunner(nvidia_responses()))
        clocks = nvidia.clock_state(ctx)
        self.assertIn("0", clocks)
        self.assertIn("1", clocks)
        self.assertEqual(clocks["0"]["Locked Clocks"], {"Graphics": 1200, "Memory": 8000})


class NvidiaUnlockTest(unittest.TestCase):
    def test_raises_power_limit_and_resets_clocks(self) -> None:
        runner = FakeRunner(nvidia_responses())
        ctx = make_ctx(runner=runner)
        self.assertTrue(nvidia.unlock(ctx))

        self.assertTrue(runner.called("nvidia-smi", "-i", "0", "-pl"))
        self.assertTrue(runner.called("nvidia-smi", "-i", "0", "-rac"))
        self.assertTrue(runner.called("nvidia-smi", "-i", "0", "-rgc"))
        self.assertTrue(runner.called("nvidia-smi", "-i", "0", "-rmc"))
        self.assertTrue(runner.called("nvidia-smi", "-i", "1", "-pm", "1"))

    def test_journal_keeps_the_old_power_limit(self) -> None:
        ctx = make_ctx(runner=FakeRunner(nvidia_responses()))
        nvidia.unlock(ctx)
        power_entries = [e for e in ctx.journal.entries if e["type"] == "nvidia_power_limit"]
        self.assertTrue(power_entries)
        self.assertAlmostEqual(power_entries[0]["old"], 150.0)
        self.assertAlmostEqual(power_entries[0]["new"], 220.0)

    def test_gpu_already_at_max_is_left_alone(self) -> None:
        runner = FakeRunner(nvidia_responses())
        ctx = make_ctx(runner=runner)
        nvidia.unlock(ctx)
        self.assertFalse(runner.called("nvidia-smi", "-i", "1", "-pl"))

    def test_dry_run_writes_nothing(self) -> None:
        runner = FakeRunner(nvidia_responses())
        ctx = make_ctx(runner=runner, dry_run=True)
        nvidia.unlock(ctx)
        self.assertFalse(runner.called("nvidia-smi", "-i", "0", "-pl"))
        self.assertEqual(len(ctx.journal), 0)

    def test_no_gpu_is_reported_as_unsupported(self) -> None:
        runner = FakeRunner({("nvidia-smi", "--query-gpu=index"): (0, "", "")})
        ctx = make_ctx(runner=runner)
        self.assertFalse(nvidia.unlock(ctx))
        self.assertTrue(any(a["status"] == "unsupported" for a in ctx.actions))


if __name__ == "__main__":
    unittest.main()
