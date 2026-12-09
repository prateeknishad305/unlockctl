"""End to end test for the thin and light AMD APU path.

A fake ryzenadj binary stands in for the real one: it prints a power
metric table and remembers what was written to it.
"""

from __future__ import annotations

import io
import json
import os
import stat
import tempfile
import unittest
from contextlib import redirect_stdout

from unlockctl import cli
from tests.helpers import make_tree, path_in

FAKE_RYZENADJ = """#!/usr/bin/env python3
import json
import os
import sys

STATE = os.environ["FAKE_RYZENADJ_STATE"]

LIMITS = {
    "stapm-limit": 15.0,
    "fast-limit": 30.0,
    "slow-limit": 25.0,
    "vrm-current": 35.0,
    "vrmmax-current": 45.0,
    "tctl-temp": 94.0,
}

if os.path.exists(STATE):
    with open(STATE) as fh:
        LIMITS = json.load(fh)

for arg in sys.argv[1:]:
    if arg.startswith("--") and "=" in arg:
        name, value = arg[2:].split("=", 1)
        if name in LIMITS:
            LIMITS[name] = int(value) / 1000.0 if name.endswith("limit") and name != "tctl-temp" else int(value)
        elif name == "max-gfxclk":
            LIMITS[name] = int(value)

with open(STATE, "w") as fh:
    json.dump(LIMITS, fh)

if "--info" in sys.argv:
    print("CPU Family: Mendocino")
    print("Version: v0.18.0")
    print("| Name | Value | Parameter |")
    print("| ------------------- | ---------- | ----------------- |")
    for name, value in LIMITS.items():
        print("| {0} | {1:.3f} | {0} |".format(name, value))
"""

AMD_MACHINE = {
    "/proc/cpuinfo": (
        "processor\t: 0\n"
        "vendor_id\t: AuthenticAMD\n"
        "model name\t: AMD Ryzen 5 7520U with Radeon 610M\n"
    ),
    "/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor": "schedutil\n",
    "/sys/devices/system/cpu/cpu0/cpufreq/scaling_available_governors": (
        "performance schedutil powersave\n"
    ),
    "/sys/devices/system/cpu/cpufreq/boost": "0\n",
    "/sys/class/drm/card0/device/power_dpm_force_performance_level": "auto\n",
    "/sys/class/drm/card0/device/hwmon/hwmon2/name": "amdgpu\n",
    "/sys/class/drm/card0/device/hwmon/hwmon2/power1_cap": "8000000\n",
    "/sys/class/drm/card0/device/hwmon/hwmon2/power1_cap_max": "15000000\n",
}


class AmdMobileTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp()
        self.state = tempfile.mkdtemp()
        self.bin = tempfile.mkdtemp()
        self.fake_state = os.path.join(self.bin, "state.json")

        script = os.path.join(self.bin, "ryzenadj")
        with open(script, "w") as fh:
            fh.write(FAKE_RYZENADJ)
        os.chmod(script, os.stat(script).st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)

        self.old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = self.bin + ":" + self.old_path
        os.environ["FAKE_RYZENADJ_STATE"] = self.fake_state

        make_tree(self.root, AMD_MACHINE)

    def tearDown(self) -> None:
        os.environ["PATH"] = self.old_path
        os.environ.pop("FAKE_RYZENADJ_STATE", None)

    def _run(self, *args: str) -> str:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(["--root", self.root, "--state-dir", self.state] + list(args))
        self.assertEqual(code, 0, buf.getvalue())
        return buf.getvalue()

    def test_ryzen_mobile_profile_raises_the_long_term_limit(self) -> None:
        output = self._run("unlock", "--profile", "ryzen-mobile")

        self.assertIn("smu-power-limits", output)
        with open(self.fake_state) as fh:
            limits = json.load(fh)
        # the long term limit went from 15 W up to the 30 W burst limit
        self.assertAlmostEqual(limits["stapm-limit"], 30.0)
        self.assertAlmostEqual(limits["slow-limit"], 30.0)
        # the burst limit was already there, so it is left alone
        self.assertAlmostEqual(limits["fast-limit"], 30.0)

    def test_the_gpu_power_cap_is_raised_too(self) -> None:
        self._run("unlock", "--profile", "ryzen-mobile")
        with open(path_in(self.root, "/sys/class/drm/card0/device/hwmon/hwmon2/power1_cap")) as fh:
            self.assertEqual(int(fh.read().strip()), 15000000)

    def test_restore_puts_the_smu_limits_back(self) -> None:
        self._run("unlock", "--profile", "ryzen-mobile")
        self._run("restore")
        with open(self.fake_state) as fh:
            limits = json.load(fh)
        self.assertAlmostEqual(limits["stapm-limit"], 15.0)
        self.assertAlmostEqual(limits["slow-limit"], 25.0)

    def test_explicit_ppt_watts(self) -> None:
        self._run("unlock", "--profile", "ryzen-mobile", "--ppt-watts", "22")
        with open(self.fake_state) as fh:
            limits = json.load(fh)
        self.assertAlmostEqual(limits["stapm-limit"], 22.0)

    def test_status_shows_the_smu_ladder(self) -> None:
        output = self._run("status")
        self.assertIn("SMU", output)
        self.assertIn("STAPM", output)
        self.assertIn("15.00 W", output)


if __name__ == "__main__":
    unittest.main()
