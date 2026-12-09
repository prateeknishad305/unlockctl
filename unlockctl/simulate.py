"""Simulated chips.

A lot of what this tool does talks to hardware that no test machine
has: a System Management Network, an SMU mailbox, a CPU topology with
holes in it. This module builds those in a throwaway directory so the
logic can be exercised against a whole range of chips - a desktop part
with everything enabled, a mobile APU with SMT switched off, a console
APU with a core hidden behind an SMU mask - without any of them being
real.

Run it with:

    python3 -m unlockctl.simulate
"""

from __future__ import annotations

import struct
import sys
import tempfile
from typing import Dict, List, Optional

from . import cores
from .context import Context
from .smn import (
    Q3_ARG,
    Q3_CMD,
    Q3_RSP,
    SMN_DATA_OFFSET,
    SMN_INDEX_OFFSET,
    ConfigBus,
)

# SMN address of the core presence mask on the parts that have one.
BC250_MASK_REGISTER = 0x5A870


class FakeConfigBus(ConfigBus):
    """A PCI config space that behaves like the AMD SMN index/data pair.

    Registers live in a dict. Writing the index register picks the
    address; reading or writing the data register touches it. When the
    SMU message register is written, the mailbox answers the way the
    hardware answers it: message 0x98 stores an all ones value in the
    register named by argument 0.
    """

    def __init__(
        self,
        registers: Optional[Dict[int, int]] = None,
        mail_status: int = 0x01,
        apply_message: bool = True,
    ) -> None:
        self.registers: Dict[int, int] = dict(registers or {})
        self.registers.setdefault(Q3_RSP, 0x01)
        self.mail_status = mail_status
        self.apply_message = apply_message
        self.index = 0
        self.writes: List[tuple] = []

    def read(self, offset: int, size: int) -> bytes:
        if offset == SMN_DATA_OFFSET:
            return struct.pack("<I", self.registers.get(self.index, 0))
        return b"\x00" * size

    def write(self, offset: int, data: bytes) -> None:
        if offset == SMN_INDEX_OFFSET:
            self.index = struct.unpack("<I", data)[0]
            return
        if offset != SMN_DATA_OFFSET:
            return
        value = struct.unpack("<I", data)[0]
        self.registers[self.index] = value
        self.writes.append((self.index, value))
        self._answer_the_mailbox()

    def _answer_the_mailbox(self) -> None:
        if self.index != Q3_CMD or not self.apply_message:
            return
        # The SMU only carries the message out when it accepts it. A
        # refusal leaves the target register alone.
        if self.mail_status == 0x01:
            target = self.registers.get(Q3_ARG, 0)
            current = self.registers.get(target, 0)
            self.registers[target] = (current & 0xFFFFFF00) | 0xFF
        self.registers[Q3_RSP] = self.mail_status


# The chips to simulate. Every one of them is a real shape that shows up
# in the wild.
CHIPS: List[Dict[str, object]] = [
    {
        "name": "Ryzen 7 5800X, everything enabled",
        "vendor": "AuthenticAMD",
        "model": "AMD Ryzen 7 5800X",
        "core_ids": list(range(8)),
        "threads_per_core": 2,
        "expect": "complete",
    },
    {
        "name": "Ryzen 3 7330U, SMT switched off in the BIOS",
        "vendor": "AuthenticAMD",
        "model": "AMD Ryzen 3 7330U with Radeon 6 Graphics",
        "core_ids": list(range(4)),
        "threads_per_core": 1,
        "expect": "smt_off",
    },
    {
        "name": "Ryzen 3 7330U, two CPUs taken offline",
        "vendor": "AuthenticAMD",
        "model": "AMD Ryzen 3 7330U with Radeon 6 Graphics",
        "core_ids": list(range(4)),
        "threads_per_core": 2,
        "offline_cpus": [6, 7],
        "expect": "offline_cpus",
        "action": "enable-offline",
    },
    {
        "name": "BC-250 (PS5 APU), one core per CCX hidden",
        "vendor": "AuthenticAMD",
        "model": "AMD BC-250 APU",
        "core_ids": [0, 1, 2, 4, 5, 6],
        "threads_per_core": 2,
        "expect": "missing_cores",
    },
    {
        "name": "BC-250, SMU mask 0x77 released through the SMU",
        "vendor": "AuthenticAMD",
        "model": "AMD BC-250 APU",
        "core_ids": [0, 1, 2, 4, 5, 6],
        "threads_per_core": 2,
        "smu_mask": 0x77,
        "mask_register": BC250_MASK_REGISTER,
        "expect": "missing_cores",
        "action": "unlock-smn",
    },
    {
        "name": "BC-250, mask that does not match the core count",
        "vendor": "AuthenticAMD",
        "model": "AMD BC-250 APU",
        "core_ids": [0, 1, 2, 4, 5, 6],
        "threads_per_core": 2,
        "smu_mask": 0x55,
        "mask_register": BC250_MASK_REGISTER,
        "expect": "missing_cores",
        "action": "unlock-smn-refused",
    },
    {
        "name": "BC-250, mask written anyway with --force",
        "vendor": "AuthenticAMD",
        "model": "AMD BC-250 APU",
        "core_ids": [0, 1, 2, 4, 5, 6],
        "threads_per_core": 2,
        "smu_mask": 0x55,
        "mask_register": BC250_MASK_REGISTER,
        "expect": "missing_cores",
        "action": "unlock-smn-forced",
    },
    {
        "name": "BC-250, the SMU refuses the message",
        "vendor": "AuthenticAMD",
        "model": "AMD BC-250 APU",
        "core_ids": [0, 1, 2, 4, 5, 6],
        "threads_per_core": 2,
        "smu_mask": 0x77,
        "mask_register": BC250_MASK_REGISTER,
        "mail_status": 0xFC,
        "expect": "missing_cores",
        "action": "unlock-smn-refused",
    },
    {
        "name": "a container where the CPU list and the topology disagree",
        "vendor": "AuthenticAMD",
        "model": "AMD Ryzen 3 7330U with Radeon 6 Graphics",
        "core_ids": list(range(4)),
        "threads_per_core": 2,
        "cpuinfo_cores": 2,
        "expect": "unknown",
    },
    {
        "name": "Intel Core i7-13700H, E-cores switched off",
        "vendor": "GenuineIntel",
        "model": "13th Gen Intel(R) Core(TM) i7-13700H",
        "core_ids": list(range(8)),
        "threads_per_core": 2,
        "expect": "complete",
    },
]


def build_root(root: str, chip: Dict[str, object]) -> str:
    """Create a fake /sys and /proc for one simulated chip."""
    core_ids = list(chip.get("core_ids") or [])  # type: ignore[arg-type]
    threads = int(chip.get("threads_per_core") or 2)
    offline = set(chip.get("offline_cpus") or [])  # type: ignore[arg-type]

    cpus: List[Dict[str, object]] = []
    for core in core_ids:
        for thread in range(threads):
            cpus.append({"id": core * threads + thread, "core": core, "thread": thread})

    files: Dict[str, str] = {}
    for cpu in cpus:
        base = "{0}/cpu{1}".format(cores.CPU_ROOT, cpu["id"])
        files[base + "/topology/core_id"] = "{0}\n".format(cpu["core"])
        files[base + "/topology/physical_package_id"] = "0\n"
        siblings = [
            c["id"] for c in cpus if c["core"] == cpu["core"]
        ]
        files[base + "/topology/thread_siblings_list"] = "{0}\n".format(
            ",".join(str(s) for s in siblings)
        )
        files[base + "/online"] = "0\n" if cpu["id"] in offline else "1\n"

    files["{0}/smt/active".format(cores.CPU_ROOT)] = "{0}\n".format(
        "on" if threads > 1 else "off"
    )

    online_cpus = [c for c in cpus if c["id"] not in offline]
    blocks: List[str] = []
    for cpu in online_cpus:
        blocks.append(
            "processor\t: {0}\n"
            "vendor_id\t: {1}\n"
            "cpu family\t: 25\n"
            "model\t\t: 113\n"
            "model name\t: {2}\n"
            "stepping\t: 0\n"
            "cpu MHz\t\t: 2200.000\n"
            "cache size\t: 8192 KB\n"
            "physical id\t: 0\n"
            "siblings\t: {3}\n"
            "core id\t\t: {4}\n"
            "cpu cores\t: {5}\n"
            "apicid\t\t: {6}\n".format(
                cpu["id"],
                chip.get("vendor"),
                chip.get("model"),
                len(cpus),
                cpu["core"],
                chip.get("cpuinfo_cores", len(core_ids)),
                cpu["id"],
            )
        )
    files["/proc/cpuinfo"] = "\n".join(blocks)

    for path, content in files.items():
        full = path.lstrip("/") if root == "/" else root + "/" + path.lstrip("/")
        import os

        os.makedirs(full.rsplit("/", 1)[0], exist_ok=True)
        with open(full, "w") as fh:
            fh.write(content)
    return root


def run_scenario(chip: Dict[str, object], root: str) -> Dict[str, object]:
    """Audit one simulated chip and run the action it asks for."""
    build_root(root, chip)
    ctx = Context(root=root, allow_smn_write=True)

    topology = cores.read_topology(ctx)
    report = cores.audit(topology)

    result: Dict[str, object] = {
        "name": chip.get("name"),
        "verdict": report.get("verdict"),
        "expected": chip.get("expect"),
        "detail": report.get("summary"),
        "notes": [],
        "ok": report.get("verdict") == chip.get("expect"),
    }

    action = chip.get("action")
    if action == "enable-offline":
        cores.enable_offline(ctx)
        after = cores.read_topology(ctx)
        remaining = list(after.get("offline_cpus") or [])
        result["notes"].append(
            "offline CPUs left: {0}".format(remaining or "none")
        )
        result["ok"] = bool(result["ok"]) and not remaining
    elif action and str(action).startswith("unlock-smn"):
        register = int(chip.get("mask_register") or BC250_MASK_REGISTER)  # type: ignore[arg-type]
        bus = FakeConfigBus(
            registers={register: int(chip.get("smu_mask") or 0)},  # type: ignore[arg-type]
            mail_status=int(chip.get("mail_status") or 0x01),  # type: ignore[arg-type]
        )
        before = bus.registers.get(register, 0)
        changed = cores.unlock_cores_via_smn(
            ctx, register, force=action == "unlock-smn-forced", bus=bus
        )
        after = bus.registers.get(register, 0)
        result["notes"].append(
            "mask 0x{0:02X} -> 0x{1:02X} ({2})".format(
                before & 0xFF,
                after & 0xFF,
                "written" if changed else "left alone",
            )
        )
        if action in ("unlock-smn", "unlock-smn-forced"):
            result["ok"] = bool(result["ok"]) and changed and (after & 0xFF) == 0xFF
        else:
            result["ok"] = bool(result["ok"]) and not changed and (after & 0xFF) == before
    return result


def run_all() -> List[Dict[str, object]]:
    """Run every simulated chip through the audit."""
    results: List[Dict[str, object]] = []
    for chip in CHIPS:
        with tempfile.TemporaryDirectory() as tmp:
            results.append(run_scenario(chip, tmp))
    return results


def main(argv: Optional[List[str]] = None) -> int:
    results = run_all()
    width = max(len(str(r.get("name"))) for r in results) + 2
    print("{0:<{1}} {2:<14} {3:<14} {4}".format("chip", width, "verdict", "expected", "result"))
    print("-" * (width + 46))
    failures = 0
    for result in results:
        ok = bool(result.get("ok"))
        if not ok:
            failures += 1
        print(
            "{0:<{1}} {2:<14} {3:<14} {4}".format(
                str(result.get("name"))[: width - 2],
                width,
                str(result.get("verdict")),
                str(result.get("expected")),
                "PASS" if ok else "FAIL",
            )
        )
        for note in result.get("notes") or []:
            print("{0}    {1}".format(" " * width, note))
    print("")
    print("{0} of {1} simulated chips behaved as expected".format(
        len(results) - failures, len(results)
    ))
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
