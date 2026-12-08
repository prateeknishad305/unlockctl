"""End to end test: a fake machine, the gaming profile, then restore."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout

from unlockctl import cli
from tests.helpers import make_tree, path_in

FAKE_MACHINE = {
    "/proc/cpuinfo": (
        "processor\t: 0\n"
        "vendor_id\t: GenuineIntel\n"
        "model name\t: Intel(R) Core(TM) i7-12700H\n"
    ),
    "/sys/class/powercap/intel-rapl:0/name": "package\n",
    "/sys/class/powercap/intel-rapl:0/constraint_0_name": "long_term\n",
    "/sys/class/powercap/intel-rapl:0/constraint_0_power_limit_uw": "28000000\n",
    "/sys/class/powercap/intel-rapl:0/constraint_0_max_power_uw": "65000000\n",
    "/sys/class/powercap/intel-rapl:0/constraint_0_min_power_uw": "5000000\n",
    "/sys/class/powercap/intel-rapl:0/constraint_1_name": "short_term\n",
    "/sys/class/powercap/intel-rapl:0/constraint_1_power_limit_uw": "28000000\n",
    "/sys/class/powercap/intel-rapl:0/constraint_1_max_power_uw": "65000000\n",
    "/sys/class/powercap/intel-rapl:0/constraint_1_min_power_uw": "5000000\n",
    "/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor": "schedutil\n",
    "/sys/devices/system/cpu/cpu0/cpufreq/scaling_available_governors": (
        "performance schedutil powersave\n"
    ),
    "/sys/devices/system/cpu/cpu0/cpufreq/energy_performance_preference": "balance\n",
    "/sys/devices/system/cpu/cpu0/cpufreq/energy_performance_available_preferences": (
        "performance balance\n"
    ),
    "/sys/devices/system/cpu/cpufreq/boost": "0\n",
    "/sys/devices/system/cpu/intel_pstate/no_turbo": "1\n",
    "/sys/class/drm/card0/device/power_dpm_force_performance_level": "auto\n",
    "/sys/class/drm/card0/device/pp_od_clk_voltage": (
        "OD_SCLK: 300 2100\n"
        "OD_MCLK: 625 10000\n"
        "OD_RANGE: SCLK: 300 2400 MCLK: 625 11000 VODDC: 700 1200\n"
    ),
    "/sys/class/drm/card0/device/hwmon/hwmon2/name": "amdgpu\n",
    "/sys/class/drm/card0/device/hwmon/hwmon2/power1_cap": "200000000\n",
    "/sys/class/drm/card0/device/hwmon/hwmon2/power1_cap_max": "260000000\n",
}


class EndToEndTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp()
        self.state = tempfile.mkdtemp()
        make_tree(self.root, FAKE_MACHINE)

    def _read(self, name: str) -> str:
        with open(path_in(self.root, name)) as fh:
            return fh.read().strip()

    def _run(self, *args: str) -> str:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(
                ["--root", self.root, "--state-dir", self.state] + list(args)
            )
        self.assertEqual(code, 0, buf.getvalue())
        return buf.getvalue()

    def _journal(self) -> list:
        with open(os.path.join(self.state, "state.json")) as fh:
            return json.load(fh)["entries"]

    def test_gaming_profile_then_restore(self) -> None:
        self._run("unlock", "--profile", "gaming")

        self.assertEqual(
            self._read("/sys/class/powercap/intel-rapl:0/constraint_0_power_limit_uw"),
            "65000000",
        )
        self.assertEqual(
            self._read("/sys/class/powercap/intel-rapl:0/constraint_1_power_limit_uw"),
            "65000000",
        )
        self.assertEqual(self._read("/sys/devices/system/cpu/cpufreq/boost"), "1")
        self.assertEqual(self._read("/sys/devices/system/cpu/intel_pstate/no_turbo"), "0")
        self.assertEqual(
            self._read("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor"), "performance"
        )
        self.assertEqual(
            self._read("/sys/class/drm/card0/device/hwmon/hwmon2/power1_cap"), "260000000"
        )

        self._run("restore")

        self.assertEqual(
            self._read("/sys/class/powercap/intel-rapl:0/constraint_0_power_limit_uw"),
            "28000000",
        )
        self.assertEqual(self._read("/sys/devices/system/cpu/cpufreq/boost"), "0")
        self.assertEqual(self._read("/sys/devices/system/cpu/intel_pstate/no_turbo"), "1")
        self.assertEqual(
            self._read("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor"), "schedutil"
        )
        self.assertEqual(
            self._read("/sys/class/drm/card0/device/hwmon/hwmon2/power1_cap"), "200000000"
        )

    def test_dry_run_leaves_the_machine_alone(self) -> None:
        self._run("--dry-run", "unlock", "--profile", "gaming")
        self.assertEqual(
            self._read("/sys/class/powercap/intel-rapl:0/constraint_0_power_limit_uw"),
            "28000000",
        )
        self.assertEqual(self._read("/sys/devices/system/cpu/cpufreq/boost"), "0")

    def test_status_reports_the_caps(self) -> None:
        output = self._run("status")
        self.assertIn("28.00 W", output)
        self.assertIn("65.00 W", output)
        self.assertIn("i7-12700H", output)

    def test_max_profile_records_the_overdrive_commands(self) -> None:
        self._run("unlock", "--profile", "max")
        # pp_od_clk_voltage is a command interface: every write is one
        # command, so the journal is what shows what was asked for.
        od_entries = [e for e in self._journal() if e["type"] == "amdgpu_od"]
        self.assertTrue(od_entries)
        self.assertIn("s 1 2400", od_entries[0]["applied"])
        self.assertIn("m 1 11000", od_entries[0]["applied"])
        self.assertEqual(od_entries[0]["applied"][-1], "c")
        # the restore list puts the old ceilings back
        self.assertIn("s 1 2100", od_entries[0]["restore"])
        self.assertIn("m 1 10000", od_entries[0]["restore"])

    def test_journal_is_removed_after_a_restore(self) -> None:
        self._run("unlock", "--profile", "gaming")
        self.assertTrue(os.path.exists(os.path.join(self.state, "state.json")))
        self._run("restore")
        self.assertFalse(os.path.exists(os.path.join(self.state, "state.json")))


if __name__ == "__main__":
    unittest.main()
