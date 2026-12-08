"""Tests for the Intel backend using a fake sysfs root."""

from __future__ import annotations

import tempfile
import unittest

from unlockctl import intel
from tests.helpers import make_ctx, make_tree, path_in


class IntelPowerLimitTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        make_tree(
            self.tmp,
            {
                "/sys/class/powercap/intel-rapl:0/name": "package\n",
                "/sys/class/powercap/intel-rapl:0/constraint_0_name": "long_term\n",
                "/sys/class/powercap/intel-rapl:0/constraint_0_power_limit_uw": "28000000\n",
                "/sys/class/powercap/intel-rapl:0/constraint_0_max_power_uw": "65000000\n",
                "/sys/class/powercap/intel-rapl:0/constraint_0_min_power_uw": "5000000\n",
                "/sys/class/powercap/intel-rapl:0/constraint_1_name": "short_term\n",
                "/sys/class/powercap/intel-rapl:0/constraint_1_power_limit_uw": "28000000\n",
                "/sys/class/powercap/intel-rapl:0/constraint_1_max_power_uw": "65000000\n",
                "/sys/class/powercap/intel-rapl:0/constraint_1_min_power_uw": "5000000\n",
            },
        )
        self.ctx = make_ctx(root=self.tmp)

    def _read(self, name: str) -> str:
        with open(path_in(self.tmp, name)) as fh:
            return fh.read().strip()

    def test_read_limits(self) -> None:
        zones = intel.read_limits(self.ctx)
        self.assertEqual(len(zones), 1)
        self.assertAlmostEqual(zones[0]["pl1"]["watts"], 28.0)
        self.assertAlmostEqual(zones[0]["pl1"]["max_watts"], 65.0)

    def test_apply_raises_to_max(self) -> None:
        self.assertTrue(intel.apply_power_limits(self.ctx))
        self.assertEqual(
            self._read("/sys/class/powercap/intel-rapl:0/constraint_0_power_limit_uw"),
            "65000000",
        )

    def test_apply_records_undo(self) -> None:
        intel.apply_power_limits(self.ctx)
        self.assertEqual(len(self.ctx.journal), 2)
        entry = self.ctx.journal.entries[0]
        self.assertEqual(entry["type"], "file")
        self.assertEqual(entry["old"], "28000000")
        self.assertEqual(entry["new"], "65000000")

    def test_explicit_override(self) -> None:
        intel.apply_power_limits(self.ctx, pl1=45.0, pl2=45.0)
        self.assertEqual(
            self._read("/sys/class/powercap/intel-rapl:0/constraint_0_power_limit_uw"),
            "45000000",
        )

    def test_override_below_hardware_minimum_is_skipped(self) -> None:
        intel.apply_power_limits(self.ctx, pl1=1.0)
        self.assertEqual(
            self._read("/sys/class/powercap/intel-rapl:0/constraint_0_power_limit_uw"),
            "28000000",
        )

    def test_dry_run_changes_nothing(self) -> None:
        ctx = make_ctx(root=self.tmp, dry_run=True)
        intel.apply_power_limits(ctx)
        self.assertEqual(
            self._read("/sys/class/powercap/intel-rapl:0/constraint_0_power_limit_uw"),
            "28000000",
        )
        self.assertEqual(len(ctx.journal), 0)

    def test_no_powercap_zone_is_reported_as_unsupported(self) -> None:
        ctx = make_ctx(root=tempfile.mkdtemp())
        self.assertFalse(intel.apply_power_limits(ctx))
        self.assertTrue(any(a["status"] == "unsupported" for a in ctx.actions))


if __name__ == "__main__":
    unittest.main()
