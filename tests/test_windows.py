"""Tests for the Windows backend.

There is no Windows machine in the test suite, so the power plan and
the processor topology are handed over by fakes: a runner that answers
powercfg the way the real one does, and a probe that reports the CPU
sets the way the Win32 API does.
"""

from __future__ import annotations

import struct
import unittest

from unlockctl import cores, platform, profiles, windows
from unlockctl.simulate import FakeMachine
from tests.helpers import make_ctx


POWER_PLAN = {
    "PERFEPP": 1,
    "PERFBOOSTMODE": 1,
    "PROCTHROTTLEMIN": 5,
    "PROCTHROTTLEMAX": 100,
    "CPMINCORES": 4,
}


def windows_ctx(machine=None, probe=None, dry_run: bool = False):
    machine = machine or FakeMachine(power_plan=dict(POWER_PLAN), windows=True)
    ctx = make_ctx(
        runner=machine, platform_name="windows", probe=probe, dry_run=dry_run
    )
    return ctx, machine


def cpu_set_buffer(entries):
    """A GetSystemCpuSetInformation buffer.

    Each record is 24 bytes: the size, the type, the CPU id, the
    group, the logical processor index, the core index, the last parked
    core index, the NUMA node, the efficiency class and the flags.
    """
    buffer = b""
    for cpu_id, group, logical, core, parked in entries:
        flags = 0x01 if parked else 0x00
        buffer += struct.pack(
            "<IIIHBBBBBB4x", 24, 0, cpu_id, group, logical, core, core, 0, 0, flags
        )
    return buffer


class PlatformTest(unittest.TestCase):
    def test_linux_and_windows_are_recognised(self) -> None:
        self.assertTrue(platform.Platform("linux").is_linux)
        self.assertTrue(platform.Platform("windows").is_windows)
        self.assertFalse(platform.Platform("linux").is_windows)

    def test_the_features_of_each_platform(self) -> None:
        linux = platform.Platform("linux")
        windows_platform = platform.Platform("windows")
        self.assertTrue(linux.supports("msr"))
        self.assertFalse(windows_platform.supports("msr"))
        self.assertTrue(windows_platform.supports("powercfg"))
        self.assertTrue(windows_platform.supports("nvidia-smi"))
        self.assertFalse(linux.supports("powercfg"))


class PowerPlanTest(unittest.TestCase):
    def test_the_plan_is_read(self) -> None:
        ctx, _machine = windows_ctx()
        state = windows.read_state(ctx)
        self.assertEqual(state["epp"], 1)
        self.assertEqual(state["boost_mode"], 1)
        self.assertEqual(state["throttle_min"], 5)
        self.assertEqual(state["min_cores"], 4)

    def test_the_settings_are_parsed_from_the_table_form(self) -> None:
        text = (
            "    GUID Alias                            Current AC Power Setting Index\n"
            "    ---------------------------------------\n"
            "    36687f81-984f-4e95-bc4f-d1c5319c6b43  PERFEPP                  0x00000002\n"
        )
        self.assertEqual(windows.parse_setting_value(text, "PERFEPP"), 2)

    def test_the_settings_are_parsed_from_the_old_form(self) -> None:
        text = "    Current AC Power Setting Index: 0x00000003\n"
        self.assertEqual(windows.parse_setting_value(text, "PERFEPP"), 3)

    def test_unlock_cpu_sets_the_performance_state(self) -> None:
        ctx, machine = windows_ctx()
        self.assertTrue(windows.unlock_cpu(ctx))

        self.assertEqual(machine.power_plan["PERFEPP"], 0)
        self.assertEqual(machine.power_plan["PERFBOOSTMODE"], 2)
        self.assertEqual(machine.power_plan["PROCTHROTTLEMIN"], 100)

        entries = [e for e in ctx.journal.entries if e["type"] == "powercfg"]
        self.assertTrue(entries)
        self.assertEqual(entries[0]["alias"], "PERFEPP")
        self.assertEqual(entries[0]["old"], 1)

    def test_unpark_cores_switches_the_parking_off(self) -> None:
        ctx, machine = windows_ctx()
        self.assertTrue(windows.unpark_cores(ctx))
        self.assertEqual(machine.power_plan["CPMINCORES"], 0)

    def test_a_dry_run_changes_nothing(self) -> None:
        ctx, machine = windows_ctx(dry_run=True)
        windows.unlock_cpu(ctx)
        self.assertEqual(machine.power_plan["PERFEPP"], 1)
        self.assertEqual(len(ctx.journal), 0)


class RestoreTest(unittest.TestCase):
    def test_the_power_plan_goes_back_the_way_it_was(self) -> None:
        from unlockctl import restore
        from unlockctl.state import Journal

        ctx, machine = windows_ctx()
        windows.unlock_cpu(ctx)
        self.assertEqual(machine.power_plan["PERFEPP"], 0)

        count = restore.restore(ctx, Journal(entries=ctx.journal.entries))
        self.assertEqual(count, len(ctx.journal))
        self.assertEqual(machine.power_plan["PERFEPP"], 1)
        self.assertEqual(machine.power_plan["PERFBOOSTMODE"], 1)
        self.assertEqual(machine.power_plan["PROCTHROTTLEMIN"], 5)


class CpuSetTest(unittest.TestCase):
    def test_the_cpu_set_buffer_is_parsed(self) -> None:
        buffer = cpu_set_buffer(
            [
                (0, 0, 0, 0, False),
                (1, 0, 1, 0, False),
                (2, 0, 2, 1, True),
                (3, 0, 3, 1, True),
            ]
        )
        sets = windows.parse_cpu_sets(buffer)
        self.assertEqual(len(sets), 4)
        self.assertFalse(sets[0]["parked"])
        self.assertTrue(sets[2]["parked"])
        self.assertEqual(sets[2]["core"], 1)

    def test_a_core_counts_as_parked_when_all_its_threads_are(self) -> None:
        sets = [
            {"group": 0, "core": 0, "parked": False},
            {"group": 0, "core": 1, "parked": True},
            {"group": 0, "core": 1, "parked": True},
            {"group": 0, "core": 2, "parked": True},
            {"group": 0, "core": 2, "parked": False},
        ]
        self.assertEqual(windows._fully_parked_cores(sets), 1)


class TopologyTest(unittest.TestCase):
    def _probe(self):
        def probe():
            sets = []
            for index in range(16):
                core = index // 2
                sets.append(
                    {
                        "id": index,
                        "group": 0,
                        "logical": index,
                        "core": core,
                        "parked": core >= 6,
                    }
                )
            return {
                "logical_processors": 16,
                "physical_cores": 8,
                "cpu_sets": sets,
                "parked": [i for i in range(16) if i // 2 >= 6],
            }

        return probe

    def test_the_topology_comes_from_the_probe(self) -> None:
        ctx, _machine = windows_ctx(probe=self._probe())
        topology = cores.read_topology(ctx)
        self.assertEqual(topology["cores_visible"], 6)
        self.assertEqual(topology["cores_enumerated"], 8)
        self.assertEqual(topology["threads_visible"], 12)
        self.assertEqual(topology["threads_per_core"], 2)

    def test_the_parked_cores_are_reported(self) -> None:
        ctx, _machine = windows_ctx(probe=self._probe())
        report = cores.audit(cores.read_topology(ctx))
        self.assertEqual(report["verdict"], "parked_cores")
        kinds = [f["kind"] for f in report["findings"]]
        self.assertIn("parked_cores", kinds)


class ProfileTest(unittest.TestCase):
    def test_the_windows_profile_uses_the_power_plan(self) -> None:
        names = [name for name, _step in profiles.steps_for("gaming", "windows")]
        self.assertIn("cpu-power-plan", names)
        self.assertIn("core-recovery", names)

    def test_the_windows_profile_has_no_msr_steps(self) -> None:
        names = [name for name, _step in profiles.steps_for("max", "windows")]
        self.assertNotIn("intel-turbo", names)
        self.assertNotIn("amd-cpb", names)

    def test_the_linux_profile_is_unchanged_by_the_platform(self) -> None:
        linux = [name for name, _step in profiles.steps_for("gaming", "linux")]
        self.assertIn("cpu-governor", linux)
        self.assertIn("cpu-power-limits", linux)


if __name__ == "__main__":
    unittest.main()
