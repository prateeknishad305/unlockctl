"""Tests for the CPU core audit and the two core restorations.

The chips used here are simulated ones: a desktop part with nothing
wrong, a mobile APU with SMT switched off, a console APU with a core
hidden behind an SMU mask. They are built by unlockctl.simulate, so the
same code path that runs on a real machine is what gets tested.
"""

from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stdout

from unlockctl import cli, cores, restore, simulate
from unlockctl.smn import MSG_WRITE_ALL_ONES, Smn, smu_message
from unlockctl.state import Journal
from tests.helpers import make_ctx


def chip_root(**kwargs) -> str:
    """Build a fake root that looks like the given simulated chip."""
    tmp = tempfile.mkdtemp()
    chip = {
        "vendor": "AuthenticAMD",
        "model": "AMD Ryzen 3 7330U with Radeon 6 Graphics",
    }
    chip.update(kwargs)
    simulate.build_root(tmp, chip)
    return tmp


def mask_bus(mask: int = 0x77, status: int = 0x01):
    return simulate.FakeConfigBus(
        registers={simulate.BC250_MASK_REGISTER: mask}, mail_status=status
    )


class SmnTest(unittest.TestCase):
    def test_registers_round_trip(self) -> None:
        bus = simulate.FakeConfigBus(registers={0x1234: 0xABCD})
        smn = Smn(bus)
        self.assertEqual(smn.read(0x1234), 0xABCD)
        smn.write(0x1234, 0x1111)
        self.assertEqual(smn.read(0x1234), 0x1111)

    def test_the_mailbox_carries_the_message_out(self) -> None:
        bus = simulate.FakeConfigBus(registers={simulate.BC250_MASK_REGISTER: 0x77})
        status = smu_message(Smn(bus), MSG_WRITE_ALL_ONES, simulate.BC250_MASK_REGISTER)
        self.assertEqual(status, 0x01)
        self.assertEqual(bus.registers[simulate.BC250_MASK_REGISTER] & 0xFF, 0xFF)


class TopologyTest(unittest.TestCase):
    def test_a_complete_chip_is_not_flagged(self) -> None:
        tmp = chip_root(core_ids=[0, 1, 2, 3], threads_per_core=2)
        report = cores.audit(cores.read_topology(make_ctx(root=tmp)))
        self.assertEqual(report["verdict"], "complete")
        self.assertEqual(report["cores_visible"], 4)
        self.assertEqual(report["threads_visible"], 8)
        self.assertEqual(report["threads_per_core"], 2)
        self.assertEqual(report["findings"], [])

    def test_smt_switched_off_is_reported(self) -> None:
        tmp = chip_root(core_ids=[0, 1, 2, 3], threads_per_core=1)
        report = cores.audit(cores.read_topology(make_ctx(root=tmp)))
        self.assertEqual(report["verdict"], "smt_off")
        kinds = [f["kind"] for f in report["findings"]]
        self.assertIn("smt_off", kinds)

    def test_offline_cpus_are_found(self) -> None:
        tmp = chip_root(core_ids=[0, 1, 2, 3], threads_per_core=2, offline_cpus=[6, 7])
        report = cores.audit(cores.read_topology(make_ctx(root=tmp)))
        self.assertEqual(report["verdict"], "offline_cpus")
        self.assertEqual(report["offline_cpus"], [6, 7])
        self.assertEqual(report["threads_visible"], 6)

    def test_a_topology_that_disagrees_with_the_cpu_list_is_flagged(self) -> None:
        tmp = chip_root(core_ids=[0, 1, 2, 3], threads_per_core=2, cpuinfo_cores=2)
        report = cores.audit(cores.read_topology(make_ctx(root=tmp)))
        self.assertEqual(report["verdict"], "unknown")
        kinds = [f["kind"] for f in report["findings"]]
        self.assertIn("topology_mismatch", kinds)

    def test_cores_that_were_never_enumerated_are_found(self) -> None:
        tmp = chip_root(core_ids=[0, 1, 2, 4, 5, 6], threads_per_core=2)
        report = cores.audit(cores.read_topology(make_ctx(root=tmp)))
        self.assertEqual(report["verdict"], "missing_cores")
        gaps = dict(report["core_id_gaps"])
        self.assertEqual(gaps[0], [3])
        self.assertEqual(report["apicid_gaps"], [6, 7])
        finding = [f for f in report["findings"] if f["kind"] == "missing_cores"][0]
        self.assertFalse(finding["restorable"])


class EnableOfflineTest(unittest.TestCase):
    def test_offline_cpus_come_back(self) -> None:
        tmp = chip_root(core_ids=[0, 1, 2, 3], threads_per_core=2, offline_cpus=[6, 7])
        ctx = make_ctx(root=tmp)
        self.assertTrue(cores.enable_offline(ctx))

        report = cores.audit(cores.read_topology(ctx))
        self.assertEqual(report["offline_cpus"], [])
        self.assertEqual(report["threads_visible"], 8)

        self.assertEqual(len(ctx.journal), 2)
        entry = ctx.journal.entries[0]
        self.assertEqual(entry["type"], "file")
        self.assertEqual(entry["old"], "0")
        self.assertEqual(entry["new"], "1")
        self.assertIn("cpu6", entry["path"])

    def test_restoring_puts_the_cpus_back_offline(self) -> None:
        tmp = chip_root(core_ids=[0, 1, 2, 3], threads_per_core=2, offline_cpus=[6, 7])
        ctx = make_ctx(root=tmp)
        cores.enable_offline(ctx)

        journal = Journal(entries=ctx.journal.entries)
        self.assertEqual(restore.restore(ctx, journal), 2)
        self.assertEqual(cores.read_topology(ctx)["offline_cpus"], [6, 7])

    def test_nothing_to_do_when_every_cpu_is_online(self) -> None:
        tmp = chip_root(core_ids=[0, 1, 2, 3], threads_per_core=2)
        ctx = make_ctx(root=tmp)
        self.assertFalse(cores.enable_offline(ctx))
        self.assertEqual(len(ctx.journal), 0)

    def test_a_dry_run_changes_nothing(self) -> None:
        tmp = chip_root(core_ids=[0, 1, 2, 3], threads_per_core=2, offline_cpus=[6, 7])
        ctx = make_ctx(root=tmp, dry_run=True)
        cores.enable_offline(ctx)
        self.assertEqual(cores.read_topology(ctx)["offline_cpus"], [6, 7])
        self.assertEqual(len(ctx.journal), 0)


class CoreMaskTest(unittest.TestCase):
    def test_the_mask_is_released_through_the_smu(self) -> None:
        tmp = chip_root(core_ids=[0, 1, 2, 4, 5, 6], threads_per_core=2)
        ctx = make_ctx(root=tmp, allow_smn=True)
        bus = mask_bus(0x77)

        self.assertTrue(
            cores.unlock_cores_via_smn(ctx, simulate.BC250_MASK_REGISTER, bus=bus)
        )
        self.assertEqual(bus.registers[simulate.BC250_MASK_REGISTER] & 0xFF, 0xFF)
        self.assertEqual(len(ctx.journal), 1)
        entry = ctx.journal.entries[0]
        self.assertEqual(entry["type"], "smn_core_mask")
        self.assertEqual(entry["old"], 0x77)

    def test_a_mask_that_does_not_match_the_core_count_is_refused(self) -> None:
        tmp = chip_root(core_ids=[0, 1, 2, 4, 5, 6], threads_per_core=2)
        ctx = make_ctx(root=tmp, allow_smn=True)
        bus = mask_bus(0x55)

        self.assertFalse(
            cores.unlock_cores_via_smn(ctx, simulate.BC250_MASK_REGISTER, bus=bus)
        )
        self.assertEqual(bus.registers[simulate.BC250_MASK_REGISTER] & 0xFF, 0x55)
        self.assertTrue(any(a["status"] == "error" for a in ctx.actions))

    def test_force_writes_the_mask_anyway(self) -> None:
        tmp = chip_root(core_ids=[0, 1, 2, 4, 5, 6], threads_per_core=2)
        ctx = make_ctx(root=tmp, allow_smn=True)
        bus = mask_bus(0x55)

        self.assertTrue(
            cores.unlock_cores_via_smn(
                ctx, simulate.BC250_MASK_REGISTER, force=True, bus=bus
            )
        )
        self.assertEqual(bus.registers[simulate.BC250_MASK_REGISTER] & 0xFF, 0xFF)

    def test_an_smu_refusal_leaves_the_mask_alone(self) -> None:
        tmp = chip_root(core_ids=[0, 1, 2, 4, 5, 6], threads_per_core=2)
        ctx = make_ctx(root=tmp, allow_smn=True)
        bus = mask_bus(0x77, status=0xFC)

        self.assertFalse(
            cores.unlock_cores_via_smn(ctx, simulate.BC250_MASK_REGISTER, bus=bus)
        )
        self.assertEqual(bus.registers[simulate.BC250_MASK_REGISTER] & 0xFF, 0x77)
        self.assertEqual(len(ctx.journal), 0)

    def test_a_mask_that_does_not_take_is_caught(self) -> None:
        class DeafBus(simulate.FakeConfigBus):
            def _answer_the_mailbox(self) -> None:
                # acknowledge the message, but change nothing
                self.registers[0x03B10A80] = 0x01

        tmp = chip_root(core_ids=[0, 1, 2, 4, 5, 6], threads_per_core=2)
        ctx = make_ctx(root=tmp, allow_smn=True)
        bus = DeafBus(registers={simulate.BC250_MASK_REGISTER: 0x77})

        self.assertFalse(
            cores.unlock_cores_via_smn(ctx, simulate.BC250_MASK_REGISTER, bus=bus)
        )
        self.assertEqual(bus.registers[simulate.BC250_MASK_REGISTER] & 0xFF, 0x77)

    def test_the_write_needs_the_flag(self) -> None:
        tmp = chip_root(core_ids=[0, 1, 2, 4, 5, 6], threads_per_core=2)
        ctx = make_ctx(root=tmp, allow_smn=False)
        bus = mask_bus(0x77)

        self.assertFalse(
            cores.unlock_cores_via_smn(ctx, simulate.BC250_MASK_REGISTER, bus=bus)
        )
        self.assertEqual(bus.registers[simulate.BC250_MASK_REGISTER] & 0xFF, 0x77)
        self.assertTrue(
            any("--allow-smn-write" in a["detail"] for a in ctx.actions)
        )

    def test_the_mask_is_restored_by_a_power_cycle(self) -> None:
        tmp = chip_root(core_ids=[0, 1, 2, 4, 5, 6], threads_per_core=2)
        ctx = make_ctx(root=tmp, allow_smn=True)
        bus = mask_bus(0x77)
        cores.unlock_cores_via_smn(ctx, simulate.BC250_MASK_REGISTER, bus=bus)

        journal = Journal(entries=ctx.journal.entries)
        self.assertEqual(restore.restore(ctx, journal), 1)
        self.assertTrue(
            any("power cycle" in a["detail"] for a in ctx.actions)
        )


class CliCoresTest(unittest.TestCase):
    def test_cores_status_prints_a_verdict(self) -> None:
        tmp = chip_root(core_ids=[0, 1, 2, 3], threads_per_core=1)
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(["--root", tmp, "cores", "status"])
        self.assertEqual(code, 0)
        self.assertIn("verdict", buf.getvalue())
        self.assertIn("smt", buf.getvalue())

    def test_cores_without_a_subcommand_prints_the_status(self) -> None:
        tmp = chip_root(core_ids=[0, 1, 2, 3], threads_per_core=2)
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(["--root", tmp, "cores"])
        self.assertEqual(code, 0)
        self.assertIn("CPU cores", buf.getvalue())

    def test_cores_json_output(self) -> None:
        tmp = chip_root(core_ids=[0, 1, 2, 3], threads_per_core=2)
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(["--root", tmp, "--json", "cores", "status"])
        self.assertEqual(code, 0)
        self.assertIn('"verdict"', buf.getvalue())

    def test_unlock_smn_needs_a_register(self) -> None:
        with self.assertRaises(SystemExit):
            cli.main(["cores", "unlock-smn"])

    def test_enable_offline_records_a_journal(self) -> None:
        tmp = chip_root(core_ids=[0, 1, 2, 3], threads_per_core=2, offline_cpus=[6, 7])
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(
                [
                    "--root",
                    tmp,
                    "--state-dir",
                    tmp,
                    "cores",
                    "enable-offline",
                ]
            )
        self.assertEqual(code, 0)
        self.assertIn("cpu6", buf.getvalue())
        self.assertTrue(cores.read_topology(make_ctx(root=tmp))["offline_cpus"] == [])


class SimulationTest(unittest.TestCase):
    def test_every_simulated_chip_behaves_as_expected(self) -> None:
        results = simulate.run_all()
        failures = [r for r in results if not r["ok"]]
        self.assertEqual(failures, [], "simulated chips misbehaved: {0}".format(failures))
        self.assertGreaterEqual(len(results), 9)


if __name__ == "__main__":
    unittest.main()
