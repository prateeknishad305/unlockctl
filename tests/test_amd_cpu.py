"""Tests for the AMD CPU backend."""

from __future__ import annotations

import unittest
from unittest import mock

from unlockctl import amd, msr
from tests.helpers import FakeMsr, make_ctx


class AmdCpbTest(unittest.TestCase):
    def test_enable_cpb_clears_the_bit(self) -> None:
        handle = FakeMsr({msr.MSR_AMD_HWCR: 0x9000011 | msr.HWCR_CPB_DISABLE})
        ctx = make_ctx(allow_msr=True)

        with mock.patch("unlockctl.amd.msr.open_msr", return_value=handle), mock.patch(
            "unlockctl.amd.util.online_cpus", return_value=[0]
        ):
            self.assertTrue(amd.enable_cpb(ctx))

        self.assertTrue(handle.writes)
        address, value = handle.writes[0]
        self.assertEqual(address, msr.MSR_AMD_HWCR)
        self.assertFalse(value & msr.HWCR_CPB_DISABLE)
        self.assertEqual(len(ctx.journal), 1)
        self.assertEqual(ctx.journal.entries[0]["type"], "msr")

    def test_no_write_when_boost_is_already_on(self) -> None:
        handle = FakeMsr({msr.MSR_AMD_HWCR: 0x9000011})
        ctx = make_ctx(allow_msr=True)

        with mock.patch("unlockctl.amd.msr.open_msr", return_value=handle), mock.patch(
            "unlockctl.amd.util.online_cpus", return_value=[0]
        ):
            self.assertFalse(amd.enable_cpb(ctx))

        self.assertEqual(handle.writes, [])

    def test_msr_write_needs_the_flag(self) -> None:
        ctx = make_ctx(allow_msr=False)
        with mock.patch("unlockctl.amd.util.online_cpus", return_value=[0]):
            self.assertFalse(amd.enable_cpb(ctx))
        self.assertTrue(any(a["status"] == "unsupported" for a in ctx.actions))


if __name__ == "__main__":
    unittest.main()
