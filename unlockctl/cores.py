"""CPU core topology audit, and the core restorations a running Linux
system can actually perform.

Three different things get called a "dead core":

  1. SMT threads that are hidden. The core is alive and working, its
     second hardware thread is switched off. That is a BIOS or kernel
     setting, not a fault.
  2. A CPU that was taken offline. The kernel knows about it and can
     put it back online at any time.
  3. A core that was never enumerated. The firmware decided at reset
     that the core does not exist, usually because the vendor fused it
     off or because the part was down-cored for the product. No MSR or
     sysfs write brings that one back, because the platform never hands
     it to the operating system.

This module tells the three apart and only offers the two that are
really restorable: bringing an offline CPU back online, and - on the
rare part that hides cores behind a soft mask - asking the SMU to
release them.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from . import util
from .context import Context
from .smn import (
    MSG_WRITE_ALL_ONES,
    PCI_CONFIG,
    SUCCESS,
    ConfigBus,
    FileConfigBus,
    Smn,
    SmnError,
    smu_message,
)

CPU_ROOT = "/sys/devices/system/cpu"

# The core mask is a byte wide bitmask, one bit per core.
MASK_BITS = 8


def _parse_id_list(text: Optional[str]) -> List[int]:
    """Parse a sysfs id list such as "0-3,8" into a list of ints."""
    if not text:
        return []
    out: List[int] = []
    for chunk in text.replace(",", " ").split():
        if "-" in chunk:
            low, _, high = chunk.partition("-")
            try:
                start, end = int(low), int(high)
            except ValueError:
                continue
            out.extend(range(start, end + 1))
        else:
            try:
                out.append(int(chunk))
            except ValueError:
                continue
    return sorted(set(out))


def _cpuinfo(root: str = "/") -> Dict[str, object]:
    """Pull the interesting bits out of /proc/cpuinfo."""
    raw = util.read_text("/proc/cpuinfo", root) or ""
    info: Dict[str, object] = {
        "model": None,
        "vendor": None,
        "siblings": None,
        "cpu_cores": None,
        "apicids": [],
    }
    for line in raw.splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        value = value.strip()
        if key == "model name" and info["model"] is None:
            info["model"] = value
        elif key == "vendor_id" and info["vendor"] is None:
            info["vendor"] = value
        elif key == "siblings" and info["siblings"] is None:
            try:
                info["siblings"] = int(value)
            except ValueError:
                pass
        elif key == "cpu cores" and info["cpu_cores"] is None:
            try:
                info["cpu_cores"] = int(value)
            except ValueError:
                pass
        elif key == "apicid":
            try:
                info["apicids"].append(int(value))  # type: ignore[union-attr]
            except ValueError:
                pass
    return info


def read_topology(ctx: Context) -> Dict[str, object]:
    """Describe the CPU topology the kernel currently exposes."""
    root = ctx.root
    present: List[int] = []
    online: List[int] = []
    offline: List[int] = []
    core_ids: Dict[int, set] = {}
    packages: Dict[int, set] = {}
    siblings: Dict[int, List[int]] = {}

    for name in util.listdir(CPU_ROOT, root):
        if not name.startswith("cpu") or not name[3:].isdigit():
            continue
        cpu = int(name[3:])
        present.append(cpu)
        state = util.read_text("{0}/{1}/online".format(CPU_ROOT, name), root)
        if state is not None and state.strip() == "0":
            offline.append(cpu)
        else:
            online.append(cpu)

        core_id = util.read_int(
            "{0}/{1}/topology/core_id".format(CPU_ROOT, name), root
        )
        package = util.read_int(
            "{0}/{1}/topology/physical_package_id".format(CPU_ROOT, name), root
        )
        package = 0 if package is None else package
        core_ids.setdefault(package, set())
        packages.setdefault(package, set())
        if core_id is not None:
            core_ids[package].add(core_id)
            packages[package].add(cpu)

        raw = util.read_text(
            "{0}/{1}/topology/thread_siblings_list".format(CPU_ROOT, name), root
        )
        siblings[cpu] = _parse_id_list(raw) or [cpu]

    present.sort()
    online.sort()
    offline.sort()

    threads_per_core = 0
    for value in siblings.values():
        threads_per_core = max(threads_per_core, len(set(value)))

    visible_cores = sum(len(ids) for ids in core_ids.values())

    gaps: List[Tuple[int, List[int]]] = []
    for package, ids in sorted(core_ids.items()):
        if not ids:
            continue
        missing = [i for i in range(0, max(ids) + 1) if i not in ids]
        if missing:
            gaps.append((package, missing))

    cpuinfo = _cpuinfo(root)
    apicids = sorted(cpuinfo.get("apicids") or [])  # type: ignore[arg-type]
    apic_gaps: List[int] = []
    if apicids:
        apic_gaps = [i for i in range(min(apicids), max(apicids) + 1) if i not in apicids]

    smt_raw = util.read_text("{0}/smt/active".format(CPU_ROOT), root)
    smt_active = {"1": "on", "0": "off"}.get((smt_raw or "").strip(), smt_raw)

    return {
        "model": cpuinfo.get("model"),
        "vendor": cpuinfo.get("vendor"),
        "present": present,
        "online": online,
        "offline_cpus": offline,
        "cores_visible": visible_cores,
        "threads_visible": len(online),
        "threads_per_core": threads_per_core,
        "core_id_gaps": gaps,
        "apicids": apicids,
        "apicid_gaps": apic_gaps,
        "smt_active": smt_active,
        "smt_control": util.read_text("{0}/smt/control".format(CPU_ROOT), root),
        "cpuinfo": cpuinfo,
        "cpuinfo_cores": cpuinfo.get("cpu_cores"),
        "cpuinfo_siblings": cpuinfo.get("siblings"),
        "thread_siblings": siblings,
    }


def audit(topology: Dict[str, object]) -> Dict[str, object]:
    """Classify the topology: what is missing, and what can be done."""
    findings: List[Dict[str, object]] = []

    offline = list(topology.get("offline_cpus") or [])  # type: ignore[arg-type]
    gaps = list(topology.get("core_id_gaps") or [])  # type: ignore[arg-type]
    apic_gaps = list(topology.get("apicid_gaps") or [])  # type: ignore[arg-type]
    threads_per_core = int(topology.get("threads_per_core") or 0)
    smt_active = topology.get("smt_active")
    cpuinfo = topology.get("cpuinfo") or {}

    if offline:
        findings.append(
            {
                "kind": "offline_cpus",
                "restorable": True,
                "detail": "cpu{0} is offline".format(
                    ", cpu".join(str(c) for c in offline)
                ),
                "action": "unlockctl cores enable-offline",
            }
        )

    if gaps or apic_gaps:
        detail_parts = []
        for package, missing in gaps:
            detail_parts.append(
                "package {0} is missing core id(s) {1}".format(
                    package, ", ".join(str(m) for m in missing)
                )
            )
        if apic_gaps:
            detail_parts.append(
                "APIC id(s) {0} are missing".format(
                    ", ".join(str(a) for a in apic_gaps)
                )
            )
        findings.append(
            {
                "kind": "missing_cores",
                "restorable": False,
                "detail": "; ".join(detail_parts),
                "action": (
                    "these cores were never enumerated, so no MSR or sysfs write "
                    "can bring them back; check the BIOS for a core count setting, "
                    "and see docs/CORES.md"
                ),
            }
        )

    cpuinfo_cores = cpuinfo.get("cpu_cores")
    cores_visible = int(topology.get("cores_visible") or 0)
    if cpuinfo_cores and int(cpuinfo_cores) != cores_visible:
        findings.append(
            {
                "kind": "topology_mismatch",
                "restorable": None,
                "detail": "the kernel lists {0} cores, the topology shows {1}".format(
                    cpuinfo_cores, cores_visible
                ),
                "action": (
                    "the CPU list and the sysfs topology come from different places "
                    "in a container or a VM, so take the core count here with a "
                    "grain of salt"
                ),
            }
        )

    if threads_per_core == 1:
        siblings = cpuinfo.get("siblings")
        cores = cpuinfo.get("cpu_cores")
        findings.append(
            {
                "kind": "smt_off",
                "restorable": "bios_or_kernel",
                "detail": "only one thread per core is visible",
                "action": (
                    "enable SMT in the BIOS, or drop 'nosmt' from the kernel command "
                    "line"
                    + (" (the kernel reports {0} siblings over {1} cores)".format(siblings, cores)
                       if siblings and cores else "")
                ),
            }
        )

    if not findings:
        verdict = "complete"
        summary = "every core the platform exposes is online"
    elif offline:
        verdict = "offline_cpus"
        summary = "{0} CPU(s) are offline and can be brought back".format(len(offline))
    elif gaps or apic_gaps:
        verdict = "missing_cores"
        summary = "the firmware never enumerated some cores"
    elif len(findings) == 1 and findings[0]["kind"] == "topology_mismatch":
        verdict = "unknown"
        summary = "the CPU list and the topology disagree"
    else:
        verdict = "smt_off"
        summary = "SMT is switched off"

    return {
        "verdict": verdict,
        "summary": summary,
        "model": topology.get("model"),
        "cores_visible": topology.get("cores_visible"),
        "threads_visible": topology.get("threads_visible"),
        "threads_per_core": topology.get("threads_per_core"),
        "smt_active": smt_active,
        "offline_cpus": offline,
        "core_id_gaps": gaps,
        "apicid_gaps": apic_gaps,
        "findings": findings,
    }


def render(report: Dict[str, object]) -> str:
    """Human readable version of an audit report."""
    lines: List[str] = []
    lines.append("CPU cores")
    lines.append("  model      : {0}".format(report.get("model") or "unknown"))
    lines.append(
        "  visible    : {0} core(s), {1} thread(s), {2} thread(s) per core".format(
            report.get("cores_visible"),
            report.get("threads_visible"),
            report.get("threads_per_core"),
        )
    )
    smt = report.get("smt_active")
    if smt:
        lines.append("  smt        : {0}".format(smt))
    lines.append("  verdict    : {0}".format(report.get("summary")))

    findings = list(report.get("findings") or [])  # type: ignore[arg-type]
    if not findings:
        return "\n".join(lines)

    lines.append("")
    for finding in findings:
        lines.append("  [{0}] {1}".format(finding.get("kind"), finding.get("detail")))
        lines.append("      -> {0}".format(finding.get("action")))
    return "\n".join(lines)


def enable_offline(ctx: Context) -> bool:
    """Bring CPUs that were taken offline back online."""
    topology = read_topology(ctx)
    offline = list(topology.get("offline_cpus") or [])  # type: ignore[arg-type]
    if not offline:
        ctx.skip("cores: no CPU is offline")
        return False

    touched = False
    for cpu in offline:
        path = "{0}/cpu{1}/online".format(CPU_ROOT, cpu)
        if ctx.dry_run:
            ctx.note("would bring cpu{0} online".format(cpu))
            touched = True
            continue
        ok, err = util.write_text_err(path, "1", ctx.root)
        if not ok:
            ctx.error("cannot bring cpu{0} online ({1})".format(cpu, err))
            continue
        new = ctx.read_text(path)
        if new is None or new.strip() != "1":
            ctx.error("cpu{0} did not come online".format(cpu))
            continue
        ctx.record({"type": "file", "path": path, "old": "0", "new": "1"})
        ctx.changed("cpu{0} is online again".format(cpu))
        touched = True
    return touched


def core_mask(ctx: Context, register: int, bus: Optional[ConfigBus] = None) -> Optional[int]:
    """Read the SMU core presence mask.

    Returns None when the mask cannot be read at all.
    """
    own = bus is None
    bus = bus or FileConfigBus(util.join(ctx.root, PCI_CONFIG))
    try:
        return Smn(bus).read(register)
    except SmnError as exc:
        ctx.error("cores: {0}".format(exc))
        return None
    finally:
        if own:
            bus.close()


def unlock_cores_via_smn(
    ctx: Context,
    register: int,
    force: bool = False,
    bus: Optional[ConfigBus] = None,
) -> bool:
    """Ask the SMU to release cores that are hidden behind a mask.

    This is the only path that can bring back a core the firmware never
    enumerated, and it only exists on the rare part that gates its
    cores behind a writable mask instead of a fuse. The write is
    volatile: a power cycle puts the factory mask back.
    """
    if not ctx.allow_smn_write:
        ctx.error("cores: writing the SMU core mask needs --allow-smn-write")
        return False

    topology = read_topology(ctx)
    visible_cores = int(topology.get("cores_visible") or 0)

    own = bus is None
    bus = bus or FileConfigBus(util.join(ctx.root, PCI_CONFIG))
    try:
        smn = Smn(bus)
        mask = smn.read(register)
        current = mask & 0xFF
        ctx.note(
            "core mask at 0x{0:X} is 0x{1:02X}".format(register, current)
        )

        if current == 0xFF:
            ctx.ok("cores: the mask is already 0xFF, every core is released")
            return False

        bits = bin(current).count("1")
        if bits != visible_cores and not force:
            ctx.error(
                "cores: the mask has {0} bit(s) set but {1} core(s) are visible, so "
                "this register is probably not a core mask on this chip - pass "
                "--force to write it anyway".format(bits, visible_cores)
            )
            return False

        status = smu_message(smn, MSG_WRITE_ALL_ONES, register)
        if status != SUCCESS:
            ctx.error(
                "cores: the SMU refused the message (0x{0:02X}) - is an SMU "
                "governor running?".format(status)
            )
            return False

        after = smn.read(register)
        if (after & 0xFF) != 0xFF:
            ctx.error(
                "cores: the mask reads 0x{0:02X} after the write, not 0xFF - power "
                "cycle the machine to clear it".format(after & 0xFF)
            )
            return False

        hidden = bin(0xFF & ~current).count("1")
        ctx.record(
            {
                "type": "smn_core_mask",
                "register": register,
                "old": mask,
                "new": after,
            }
        )
        ctx.changed(
            "cores: the mask is 0x{0:02X}, {1} core(s) should come back after a "
            "reboot".format(after & 0xFF, hidden)
        )
        return True
    except SmnError as exc:
        ctx.error("cores: {0}".format(exc))
        return False
    finally:
        if own:
            bus.close()
