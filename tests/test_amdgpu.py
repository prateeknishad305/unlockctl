"""Tests for the amdgpu backend using a fake sysfs root."""

from __future__ import annotations

import os
import tempfile
import unittest

from unlockctl import amdgpu
from tests.helpers import make_ctx, make_tree, path_in

# The card currently runs at 2100 MHz engine / 10000 MHz memory, and the
# hardware itself allows up to 2400 / 11000.
OD_CONTENT = (
    "OD_SCLK: 300 2100\n"
    "OD_MCLK: 625 10000\n"
    "OD_RANGE: SCLK: 300 2400 MCLK: 625 11000 VODDC: 700 1200\n"
)


class AmdGpuTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        make_tree(
            self.tmp,
            {
                "/sys/class/drm/card0/device/power_dpm_force_performance_level": "auto\n",
                "/sys/class/drm/card0/device/pp_od_clk_voltage": OD_CONTENT,
                "/sys/class/drm/card0/device/hwmon/hwmon3/name": "amdgpu\n",
                "/sys/class/drm/card0/device/hwmon/hwmon3/power1_cap": "200000000\n",
                "/sys/class/drm/card0/device/hwmon/hwmon3/power1_cap_max": "260000000\n",
            },
        )
        self.ctx = make_ctx(root=self.tmp)

    def _read(self, name: str) -> str:
        with open(path_in(self.tmp, name)) as fh:
            return fh.read().strip()

    def test_read_state(self) -> None:
        state = amdgpu.read_state(self.ctx)
        self.assertEqual(len(state), 1)
        self.assertAlmostEqual(state[0]["power_cap_watts"], 200.0)
        self.assertAlmostEqual(state[0]["power_cap_max_watts"], 260.0)
        self.assertEqual(state[0]["od"]["SCLK"], (300, 2100))
        self.assertEqual(state[0]["od_ceiling"]["SCLK"], (300, 2400))

    def test_raise_power_cap(self) -> None:
        self.assertTrue(amdgpu.raise_power_cap(self.ctx))
        self.assertEqual(
            self._read("/sys/class/drm/card0/device/hwmon/hwmon3/power1_cap"), "260000000"
        )

    def test_power_cap_journal_can_be_restored(self) -> None:
        amdgpu.raise_power_cap(self.ctx)
        self.assertEqual(len(self.ctx.journal), 1)
        entry = self.ctx.journal.entries[0]
        self.assertEqual(entry["old"], "200000000")
        self.assertEqual(entry["new"], "260000000")

    def test_overdrive_uses_the_hardware_ceiling(self) -> None:
        written = []
        original = amdgpu.util.write_text_err

        def spy(path, value, root="/"):
            written.append((path, value))
            return original(path, value, root)

        amdgpu.util.write_text_err = spy
        try:
            amdgpu.set_overdrive(self.ctx)
        finally:
            amdgpu.util.write_text_err = original

        od_path = "/sys/class/drm/card0/device/pp_od_clk_voltage"
        od_writes = [value for path, value in written if path == od_path]
        self.assertIn("s 1 2400", od_writes)
        self.assertIn("m 1 11000", od_writes)
        self.assertEqual(od_writes[-1], "c")

    def test_overdrive_journal_can_be_restored(self) -> None:
        amdgpu.set_overdrive(self.ctx)
        od_entries = [e for e in self.ctx.journal.entries if e["type"] == "amdgpu_od"]
        self.assertTrue(od_entries)
        self.assertIn("s 1 2100", od_entries[0]["restore"])
        self.assertIn("m 1 10000", od_entries[0]["restore"])

    def test_dry_run_does_not_write(self) -> None:
        ctx = make_ctx(root=self.tmp, dry_run=True)
        self.assertTrue(amdgpu.set_overdrive(ctx))
        self.assertEqual(len(ctx.journal), 0)


if __name__ == "__main__":
    unittest.main()
