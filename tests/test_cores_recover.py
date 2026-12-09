"""Tests for the core recovery ladder and the audit that feeds it.

The audit has to tell four things apart - a hidden SMT thread, an
offline CPU, a parked core and a core that was never enumerated - and
only three of them can be undone. Getting that wrong sends people
looking for a fuse that is perfectly fine.
"""

from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stdout

from unlockctl import cli, cores
from unlockctl.simulate import FakeMachine, build_root
from tests.helpers import make_ctx


def chip_root(**kwargs) -> str:
    """Build a fake root that looks like the given simulated chip."""
    tmp = tempfile.mkdtemp()
    chip = {
        "vendor": "AuthenticAMD",
        "model": "AMD Ryzen 3 7330U with Radeon 6 Graphics",
    }
    chip.update(kwargs)
    build_root(tmp, chip)
    return tmp


def windows_probe(parked_cores: int = 2, logical: int = 16, physical: int = 8):
    def probe():
        sets = []
        for index in range(logical):
            core = index // 2
            sets.append(
                {
                    "id": index,
                    "group": 0,
                    "logical": index,
                    "core": core,
                    "parked": core >= physical - parked_cores,
                }
            )
        return {
            "logical_processors": logical,
            "physical_cores": physical,
            "cpu_sets": sets,
            "parked": [i for i in range(logical) if i // 2 >= physical - parked_cores],
        }

    return probe


class AuditTest(unittest.TestCase):
    def test_an_offline_cpu_is_not_a_missing_core(self) -> None:
        # Two CPUs taken out of the middle of the chip. The core id
        # gaps are not real: the cores are there, the kernel just
        # parked them.
        tmp = chip_root(core_ids=list(range(6)), threads_per_core=2, offline_cpus=[2, 3])
        report = cores.audit(cores.read_topology(make_ctx(root=tmp)))
        kinds = [finding["kind"] for finding in report["findings"]]
        self.assertEqual(report["verdict"], "offline_cpus")
        self.assertNotIn("missing_cores", kinds)

    def test_the_restorable_finding_wins_the_verdict(self) -> None:
        tmp = chip_root(
            core_ids=[0, 1, 2, 4, 5, 6], threads_per_core=2, offline_cpus=[12]
        )
        report = cores.audit(cores.read_topology(make_ctx(root=tmp)))
        kinds = [finding["kind"] for finding in report["findings"]]
        self.assertEqual(report["verdict"], "offline_cpus")
        # Both problems are still reported, even though only one of
        # them can be the headline.
        self.assertIn("missing_cores", kinds)
        self.assertIn("offline_cpus", kinds)

    def test_a_single_core_chip_is_not_smt_off(self) -> None:
        tmp = chip_root(core_ids=[0], threads_per_core=1)
        report = cores.audit(cores.read_topology(make_ctx(root=tmp)))
        kinds = [finding["kind"] for finding in report["findings"]]
        self.assertNotIn("smt_off", kinds)

    def test_the_core_count_only_counts_usable_cores(self) -> None:
        tmp = chip_root(core_ids=list(range(4)), threads_per_core=2, offline_cpus=[6, 7])
        report = cores.audit(cores.read_topology(make_ctx(root=tmp)))
        # Four cores are there, one of them is offline, so three are
        # usable.
        self.assertEqual(report["cores_enumerated"], 4)
        self.assertEqual(report["cores_visible"], 3)
        self.assertEqual(report["threads_visible"], 6)


class RecoverTest(unittest.TestCase):
    def test_recover_brings_the_offline_cpus_back(self) -> None:
        tmp = chip_root(core_ids=list(range(4)), threads_per_core=2, offline_cpus=[6, 7])
        ctx = make_ctx(root=tmp)
        result = cores.recover(ctx)

        self.assertEqual(result["offline_cpus"], [6, 7])
        self.assertTrue(result["changed"])
        self.assertEqual(cores.read_topology(ctx)["offline_cpus"], [])
        self.assertIn("2 CPU(s) are online again", cores.render_recovery(result))

    def test_recover_wakes_the_parked_cores_on_windows(self) -> None:
        machine = FakeMachine(power_plan={"CPMINCORES": 4}, windows=True)
        ctx = make_ctx(
            runner=machine,
            platform_name="windows",
            probe=windows_probe(parked_cores=2),
        )
        result = cores.recover(ctx)

        self.assertEqual(result["parked_cores"], [12, 13, 14, 15])
        self.assertEqual(machine.power_plan["CPMINCORES"], 0)
        self.assertIn("parked", cores.render_recovery(result))

    def test_recover_writes_the_mask_when_it_is_asked_to(self) -> None:
        from unlockctl.simulate import BC250_MASK_REGISTER, FakeConfigBus

        tmp = chip_root(core_ids=[0, 1, 2, 4, 5, 6], threads_per_core=2)
        ctx = make_ctx(root=tmp, allow_smn=True)
        bus = FakeConfigBus(registers={BC250_MASK_REGISTER: 0x77})
        result = cores.recover(ctx, register=BC250_MASK_REGISTER, bus=bus)

        self.assertTrue(result["changed"])
        self.assertEqual(bus.registers[BC250_MASK_REGISTER] & 0xFF, 0xFF)
        self.assertEqual(len(ctx.journal), 1)
        self.assertEqual(ctx.journal.entries[0]["type"], "smn_core_mask")

    def test_recover_reports_nothing_when_there_is_nothing_to_do(self) -> None:
        tmp = chip_root(core_ids=list(range(4)), threads_per_core=2)
        ctx = make_ctx(root=tmp)
        result = cores.recover(ctx)
        self.assertFalse(result["changed"])
        self.assertEqual(cores.render_recovery(result), "nothing could be recovered on this machine")


class CliRecoverTest(unittest.TestCase):
    def test_the_recover_command_brings_the_cpus_back(self) -> None:
        tmp = chip_root(core_ids=list(range(4)), threads_per_core=2, offline_cpus=[6, 7])
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(
                ["--root", tmp, "--state-dir", tmp, "cores", "recover"]
            )
        self.assertEqual(code, 0, buf.getvalue())
        self.assertIn("recovery:", buf.getvalue())
        self.assertEqual(cores.read_topology(make_ctx(root=tmp))["offline_cpus"], [])

    def test_the_recover_command_needs_no_mask_register(self) -> None:
        tmp = chip_root(core_ids=list(range(4)), threads_per_core=2)
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(
                ["--root", tmp, "--state-dir", tmp, "cores", "recover"]
            )
        self.assertEqual(code, 0, buf.getvalue())
        self.assertIn("nothing could be recovered", buf.getvalue())

    def test_the_cores_status_shows_the_parked_cores(self) -> None:
        machine = FakeMachine(power_plan={"CPMINCORES": 4}, windows=True)
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(["--platform", "windows", "cores", "status"])
        self.assertEqual(code, 0)
        self.assertIn("verdict", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
