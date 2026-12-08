"""Unit tests for the MSR bit handling."""

from __future__ import annotations

import unittest

from unlockctl import msr
from tests.helpers import FakeMsr


class RaplTest(unittest.TestCase):
    def setUp(self) -> None:
        # 1/8 watt units, as on every modern Intel part.
        self.msr = FakeMsr({msr.MSR_RAPL_POWER_UNIT: 0x000A0E03})

    def test_power_unit(self) -> None:
        self.assertAlmostEqual(msr.power_unit(self.msr), 0.125)

    def test_decode_limits(self) -> None:
        # PL1 = 0x280 -> 640 * 0.125 = 80 W, PL2 = 0x4B0 -> 1200 * 0.125 = 150 W
        value = 0x280 | (1 << 15) | (0x4B0 << 32) | (1 << 47)
        self.msr.values[msr.MSR_PKG_POWER_LIMIT] = value
        decoded = msr.decode_rapl_limits(self.msr)
        self.assertAlmostEqual(decoded["pl1_watts"], 80.0)
        self.assertAlmostEqual(decoded["pl2_watts"], 150.0)
        self.assertTrue(decoded["pl1_enabled"])
        self.assertTrue(decoded["pl2_enabled"])
        self.assertFalse(decoded["locked"])

    def test_lock_bit_is_read(self) -> None:
        self.msr.values[msr.MSR_PKG_POWER_LIMIT] = 0x280 | msr.RAPL_LOCK
        decoded = msr.decode_rapl_limits(self.msr)
        self.assertTrue(decoded["locked"])

    def test_encode_preserves_other_bits(self) -> None:
        # keep the clamp bit and the time window, change the limits
        current = 0x280 | (1 << 15) | (1 << 16) | (0x40 << 17)
        new = msr.encode_rapl_limits(current, pl1_watts=65.0, pl2_watts=100.0, unit=0.125)
        self.assertEqual(new & (1 << 16), 1 << 16)
        self.assertEqual((new >> 17) & 0x7F, 0x40)
        self.assertEqual(new & msr.RAPL_PL1_MASK, int(65.0 / 0.125))
        self.assertEqual((new >> 32) & 0x7FFF, int(100.0 / 0.125))

    def test_encode_can_lock(self) -> None:
        new = msr.encode_rapl_limits(0, pl1_watts=65.0, unit=0.125, lock=True)
        self.assertTrue(new & msr.RAPL_LOCK)


class TurboTest(unittest.TestCase):
    def test_turbo_ratios_are_per_byte(self) -> None:
        handle = FakeMsr({msr.MSR_TURBO_RATIO_LIMIT: 0x2E2E2F3030313132})
        ratios = msr.turbo_ratios(handle)
        self.assertEqual(ratios[0], 0x32)
        self.assertEqual(ratios[1], 0x31)
        self.assertEqual(ratios[7], 0x2E)

    def test_lock_detection(self) -> None:
        handle = FakeMsr({msr.MSR_TURBO_RATIO_LIMIT: msr.TURBO_RATIO_LOCK})
        self.assertTrue(msr.turbo_ratio_locked(handle))

    def test_max_non_turbo_ratio(self) -> None:
        handle = FakeMsr({msr.MSR_TURBO_ACTIVATION_RATIO: 0xFF})
        self.assertEqual(msr.max_non_turbo_ratio(handle), 0xFF)


class AmdTest(unittest.TestCase):
    def test_cpb_disable_bit_is_25(self) -> None:
        self.assertEqual(msr.HWCR_CPB_DISABLE, 1 << 25)

    def test_cpb_bit_is_clear_in_normal_hwcr(self) -> None:
        # the value a healthy Zen CPU reports: boost enabled
        hwcr = 0x9000011
        self.assertFalse(hwcr & msr.HWCR_CPB_DISABLE)


if __name__ == "__main__":
    unittest.main()
