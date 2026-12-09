"""Tests for the AMD SMU backend.

The sample output is the real "ryzenadj --info" table, including the
older "Paramter" spelling and the markdown bold some versions use.
"""

from __future__ import annotations

import unittest

from unlockctl import smu
from tests.helpers import FakeRunner, make_ctx

BINARY = "/usr/local/bin/ryzenadj"

INFO_OLD = """CPU Family: Raven
SMU BIOS Interface Version: 5
Version: v0.8.3
PM Table Version: 1e0004
| Name                 | Value   | Paramter          |
|----------------------|---------|-------------------|
| STAPM LIMIT          | 15.000  | stapm-limit       |
| STAPM VALUE          | 4.469   |                   |
| PPT LIMIT FAST       | 30.000  | fast-limit        |
| PPT VALUE FAST       | 9.437   |                   |
| PPT LIMIT SLOW       | 25.000  | slow-limit        |
| PPT VALUE SLOW       | 3.779   |                   |
| StapmTimeConst       | 500.000 | stapm-time        |
| SlowPPTTimeConst     | 5.000   | slow-time         |
| PPT LIMIT APU        | nan     | apu-slow-limit    |
| PPT VALUE APU        | nan     |                   |
| TDC LIMIT VDD        | 35.000  | vrm-current       |
| TDC VALUE VDD        | 1.447   |                   |
| TDC LIMIT SOC        | 10.000  | vrmsoc-current    |
| TDC VALUE SOC        | 1.733   |                   |
| EDC LIMIT VDD        | 45.000  | vrmmax-current    |
| EDC VALUE VDD        | 44.933  |                   |
| EDC LIMIT SOC        | 13.000  | vrmsocmax-current |
| EDC VALUE SOC        | 3.535   |                   |
| THM LIMIT CORE       | 94.000  | tctl-temp         |
| THM VALUE CORE       | 37.650  |                   |
| STT LIMIT APU        | nan     | apu-skin-temp     |
| STT VALUE APU        | nan     |                   |
| CCLK Boost SETPOINT  | 50.000  | power-saving /    |
| CCLK BUSY VALUE      | 5.197   | max-performance   |
"""

INFO_NEW = """no compatible ryzen_smu kernel module found, fallback to /dev/mem
CPU Family: Cezanne
SMU BIOS Interface Version: 20
Version: v0.18.0
PM Table Version: 400005
| Name | Value | Parameter |
| ------------------- | ---------- | ----------------- |
| STAPM LIMIT | **45.000** | stapm-limit |
| STAPM VALUE | 7.644 | |
| PPT LIMIT FAST | 60.800 | fast-limit |
| PPT VALUE FAST | 8.366 | |
| PPT LIMIT SLOW | 54.000 | slow-limit |
| PPT VALUE SLOW | 6.693 | |
| PPT LIMIT APU | nan | apu-slow-limit |
| TDC LIMIT VDD | 35.000 | vrm-current |
| EDC LIMIT VDD | 45.000 | vrmmax-current |
| THM LIMIT CORE | 94.000 | tctl-temp |
"""


class TableParseTest(unittest.TestCase):
    def test_old_format(self) -> None:
        header, rows = smu.parse_table(INFO_OLD)
        self.assertEqual(header["cpu_family"], "Raven")
        self.assertEqual(header["version"], "v0.8.3")
        self.assertAlmostEqual(rows["stapm-limit"]["value"], 15.0)
        self.assertAlmostEqual(rows["fast-limit"]["value"], 30.0)
        self.assertAlmostEqual(rows["vrm-current"]["value"], 35.0)
        self.assertAlmostEqual(rows["tctl-temp"]["value"], 94.0)

    def test_new_format_with_bold_and_nan(self) -> None:
        header, rows = smu.parse_table(INFO_NEW)
        self.assertEqual(header["cpu_family"], "Cezanne")
        self.assertAlmostEqual(rows["stapm-limit"]["value"], 45.0)
        self.assertAlmostEqual(rows["fast-limit"]["value"], 60.8)
        self.assertIsNone(rows["apu-slow-limit"]["value"])

    def test_unsupported_metric_is_none(self) -> None:
        _header, rows = smu.parse_table(INFO_OLD)
        self.assertIsNone(rows["apu-skin-temp"]["value"])


class PlanTest(unittest.TestCase):
    def setUp(self) -> None:
        _header, self.rows = smu.parse_table(INFO_OLD)

    def test_default_raises_the_long_term_limit_to_the_burst_limit(self) -> None:
        plan = smu.build_plan(self.rows)
        changes = {param: value for param, value, _old in plan}
        # 30 W in the table, 30000 mW on the command line
        self.assertEqual(changes["stapm-limit"], 30000)
        self.assertEqual(changes["slow-limit"], 30000)
        # the burst limit is already 30 W, so it is not written again
        self.assertNotIn("fast-limit", changes)

    def test_default_keeps_a_limit_that_is_already_higher(self) -> None:
        _header, rows = smu.parse_table(INFO_NEW)
        plan = smu.build_plan(rows)
        changed = {param for param, _value, _old in plan}
        self.assertIn("stapm-limit", changed)
        self.assertIn("slow-limit", changed)

    def test_explicit_ppt(self) -> None:
        plan = smu.build_plan(self.rows, ppt_watts=25.0)
        changes = {param: value for param, value, _old in plan}
        self.assertEqual(changes["stapm-limit"], 25000)
        self.assertEqual(changes["fast-limit"], 25000)

    def test_explicit_current_limits(self) -> None:
        plan = smu.build_plan(self.rows, tdc_amps=40.0, edc_amps=50.0)
        changes = {param: value for param, value, _old in plan}
        self.assertEqual(changes["vrm-current"], 40000)
        self.assertEqual(changes["vrmmax-current"], 50000)

    def test_gfx_clock(self) -> None:
        plan = smu.build_plan(self.rows, gfxclk_mhz=1900)
        changes = {param: value for param, value, _old in plan}
        self.assertEqual(changes["max-gfxclk"], 1900)

    def test_nothing_to_do_when_the_limits_match(self) -> None:
        _header, rows = smu.parse_table(INFO_OLD)
        rows["stapm-limit"]["value"] = 30.0
        rows["slow-limit"]["value"] = 30.0
        plan = smu.build_plan(rows)
        self.assertEqual(plan, [])


class ApplyTest(unittest.TestCase):
    def _runner(self, table: str = INFO_OLD):
        state = {"applied": False}

        class Runner(FakeRunner):
            def __call__(self, cmd):
                cmd = list(cmd)
                self.calls.append(cmd)
                if cmd[:2] == ["test", "-x"]:
                    return 0, "", ""
                if cmd[1:] == ["--info"]:
                    if not state["applied"]:
                        return 0, table, ""
                    updated = table
                    for name in ("STAPM LIMIT", "PPT LIMIT SLOW"):
                        updated = updated.replace(
                            "| {0}          | ".format(name),
                            "| {0}          | ".format(name),
                        )
                    updated = updated.replace("| 15.000  |", "| 30.000  |")
                    updated = updated.replace("| 25.000  |", "| 30.000  |")
                    return 0, updated, ""
                if any(arg.startswith("--stapm-limit=") for arg in cmd):
                    state["applied"] = True
                    return 0, "", ""
                return 0, "", ""

        return Runner()

    def test_apply_raises_and_journals(self) -> None:
        runner = self._runner()
        ctx = make_ctx(runner=runner)
        self.assertTrue(smu.apply(ctx))

        applied = [c for c in runner.calls if any(a.startswith("--stapm-limit=") for a in c)]
        self.assertTrue(applied)
        self.assertIn("--stapm-limit=30000", applied[0])
        self.assertIn("--slow-limit=30000", applied[0])

        entries = [e for e in ctx.journal.entries if e["type"] == "smu"]
        self.assertTrue(entries)
        self.assertEqual(entries[0]["parameter"], "stapm-limit")
        self.assertAlmostEqual(entries[0]["old"], 15.0)
        self.assertAlmostEqual(entries[0]["new"], 30.0)

    def test_dry_run_writes_nothing(self) -> None:
        runner = self._runner()
        ctx = make_ctx(runner=runner, dry_run=True)
        self.assertTrue(smu.apply(ctx))
        applied = [c for c in runner.calls if any(a.startswith("--stapm-limit=") for a in c)]
        self.assertFalse(applied)
        self.assertEqual(len(ctx.journal), 0)

    def test_missing_ryzenadj_is_reported(self) -> None:
        class Runner(FakeRunner):
            def __call__(self, cmd):
                cmd = list(cmd)
                self.calls.append(cmd)
                if cmd[:2] == ["test", "-x"]:
                    return 1, "", ""
                if cmd[0] == "which":
                    return 1, "", ""
                return 0, "", ""

        ctx = make_ctx(runner=Runner())
        self.assertFalse(smu.apply(ctx))
        self.assertTrue(any(a["status"] == "unsupported" for a in ctx.actions))


if __name__ == "__main__":
    unittest.main()
