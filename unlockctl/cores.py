"""CPU core topology audit, and the core restorations a running system
can actually perform.

Four different things get called a "dead core", and only three of them
can be brought back from a running system:

  1. SMT threads that are hidden. The core is alive and working, its
     second hardware thread is switched off. That is a BIOS or kernel
     setting, not a fault.
  2. A CPU that was taken offline. The kernel knows about it and can
     put it back online at any time.
  3. A core the operating system parked. Windows puts idle cores to
     sleep and only wakes them when it feels like it, so a game that
     touches four cores gets four cores even on a sixteen core chip.
     The power plan can stop the parking.
  4. A core that was never enumerated. The firmware decided at reset
     that the core does not exist, usually because the vendor fused it
     off or because the part was down-cored for the product. No MSR or
     sysfs write brings that one back, because the platform never hands
     it to the operating system.

This module tells them apart and only offers the three that are really
restorable: bringing an offline CPU back online, waking the parked
cores, and - on the rare part that hides cores behind a soft mask -
asking the SMU to release them.

"unlockctl cores recover" walks the ladder: it tries every path that
can work on this machine, in the order that costs the least, and
reports what came back.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from . import util, windows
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

# Which finding wins the verdict when a machine has more than one
# problem. The order is "what can I do about it", most restorable
# first.
VERDICT_PRIORITY = ("offline_cpus", "parked_cores", "missing_cores", "smt_off")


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
    if ctx.is_windows:
        return _windows_topology(ctx)
    return _linux_topology(ctx)


def _linux_topology(ctx: Context) -> Dict[str, object]:
    """The topology, read from sysfs."""
    root = ctx.root
    present: List[int] = []
    online: List[int] = []
    offline: List[int] = []
    core_ids: Dict[int, set] = {}
    packages: Dict[int, set] = {}
    siblings: Dict[int, List[int]] = {}
    cpu_core: Dict[int, int] = {}
    cpu_package: Dict[int, int] = {}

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
            cpu_core[cpu] = core_id
            cpu_package[cpu] = package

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

    # Two different counts, and the difference matters:
    #
    #   cores_enumerated - the cores the platform handed to the
    #                      operating system, offline ones included.
    #   cores_visible     - the cores that are usable right now.
    cores_enumerated = sum(len(ids) for ids in core_ids.values())

    usable = set()
    for cpu in online:
        if cpu in cpu_core:
            usable.add((cpu_package[cpu], cpu_core[cpu]))
    cores_visible = len(usable)
    if not cores_visible and online:
        # No topology/core_id anywhere: fall back to the thread count.
        cores_visible = max(1, len(online) // max(1, threads_per_core))

    gaps: List[Tuple[int, List[int]]] = []
    for package, ids in sorted(core_ids.items()):
        if not ids:
            continue
        missing = [i for i in range(0, max(ids) + 1) if i not in ids]
        if missing:
            gaps.append((package, missing))

    cpuinfo = _cpuinfo(root)
    apicids = sorted(cpuinfo.get("apicids") or [])  # type: ignore[arg-type]

    # An APIC id gap only means a core is missing when the kernel's own
    # CPU list covers every CPU the platform has. In a container or a
    # VM it can be short, and then the gap says nothing at all. The
    # core id gaps above do not have that problem: they come from
    # sysfs, which is the platform's own list.
    apic_gaps: List[int] = []
    if apicids and len(apicids) == len(present):
        apic_gaps = [
            i for i in range(min(apicids), max(apicids) + 1) if i not in apicids
        ]

    smt_raw = util.read_text("{0}/smt/active".format(CPU_ROOT), root)
    smt_active = {"1": "on", "0": "off"}.get((smt_raw or "").strip(), smt_raw)

    return {
        "model": cpuinfo.get("model"),
        "vendor": cpuinfo.get("vendor"),
        "present": present,
        "online": online,
        "offline_cpus": offline,
        "cores_visible": cores_visible,
        "cores_enumerated": cores_enumerated,
        "threads_visible": len(online),
        "threads_per_core": threads_per_core,
        "core_id_gaps": gaps,
        "apicids": apicids,
        "apicid_gaps": apic_gaps,
        "parked": [],
        "parked_cores": 0,
        "smt_active": smt_active,
        "smt_control": util.read_text("{0}/smt/control".format(CPU_ROOT), root),
        "cpuinfo": cpuinfo,
        "cpuinfo_cores": cpuinfo.get("cpu_cores"),
        "cpuinfo_siblings": cpuinfo.get("siblings"),
        "thread_siblings": siblings,
    }


def _windows_topology(ctx: Context) -> Dict[str, object]:
    """The topology, read from the Win32 API.

    Windows has no /sys/devices/system/cpu, so the core audit reads the
    processor information another way.
    """
    info = windows.topology(ctx)
    logical = int(info.get("logical_processors") or 0)
    physical = int(info.get("physical_cores") or 0)
    parked = list(info.get("parked") or [])
    parked_cores = int(info.get("parked_cores") or 0)

    threads_per_core = 0
    if physical and logical:
        threads_per_core = max(1, int(round(logical / float(physical))))

    smt_active: Optional[str] = None
    if logical and physical:
        if logical == physical and physical > 1:
            smt_active = "off"
        elif logical > physical:
            smt_active = "on"

    return {
        "model": windows.cpu_model(ctx),
        "vendor": windows.cpu_vendor(ctx),
        "present": list(range(logical)),
        "online": [cpu for cpu in range(logical) if cpu not in set(parked)],
        "offline_cpus": [],
        "cores_visible": max(0, physical - parked_cores),
        "cores_enumerated": physical,
        "threads_visible": max(0, logical - len(parked)),
        "threads_per_core": threads_per_core,
        "core_id_gaps": [],
        "apicids": [],
        "apicid_gaps": [],
        "parked": parked,
        "parked_cores": parked_cores,
        "smt_active": smt_active,
        "smt_control": None,
        "cpuinfo": {},
        "cpuinfo_cores": None,
        "cpuinfo_siblings": None,
        "thread_siblings": {},
    }


def _smt_state(topology: Dict[str, object]) -> Optional[str]:
    """Is SMT switched off? "on", "off", or None when it cannot be told.

    The kernel knows the answer: /sys/devices/system/cpu/smt/active says
    whether the second thread is there. Counting the threads per core
    is the fallback, and it is the fallback that lies: a chip with one
    core has one thread per core and nothing switched off.
    """
    smt_active = topology.get("smt_active")
    cores_enumerated = int(topology.get("cores_enumerated") or 0)
    if smt_active in ("on", "off"):
        # A chip with a single core has one thread per core because
        # that is all there is, not because anything was switched off.
        if smt_active == "off" and cores_enumerated <= 1:
            return None
        return str(smt_active)

    cpuinfo = topology.get("cpuinfo") or {}
    siblings = cpuinfo.get("siblings")
    cores = cpuinfo.get("cpu_cores")
    if siblings and cores:
        siblings = int(siblings)
        cores = int(cores)
        if siblings > cores:
            return "on"
        if cores > 1:
            return "off"
    return None


def audit(topology: Dict[str, object]) -> Dict[str, object]:
    """Classify the topology: what is missing, and what can be done."""
    findings: List[Dict[str, object]] = []

    offline = list(topology.get("offline_cpus") or [])  # type: ignore[arg-type]
    gaps = list(topology.get("core_id_gaps") or [])  # type: ignore[arg-type]
    apic_gaps = list(topology.get("apicid_gaps") or [])  # type: ignore[arg-type]
    parked = list(topology.get("parked") or [])  # type: ignore[arg-type]
    parked_cores = int(topology.get("parked_cores") or 0)
    smt_state = _smt_state(topology)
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

    if parked_cores or parked:
        findings.append(
            {
                "kind": "parked_cores",
                "restorable": True,
                "detail": "{0} core(s) are parked by the operating system".format(
                    parked_cores or len(parked)
                ),
                "action": (
                    "unlockctl cores recover - the operating system parks idle "
                    "cores and a game that only touches a few of them gets a "
                    "fraction of the chip"
                ),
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
    cores_enumerated = int(topology.get("cores_enumerated") or 0)
    if cpuinfo_cores and int(cpuinfo_cores) != cores_enumerated:
        findings.append(
            {
                "kind": "topology_mismatch",
                "restorable": None,
                "detail": "the kernel lists {0} cores, the topology shows {1}".format(
                    cpuinfo_cores, cores_enumerated
                ),
                "action": (
                    "the CPU list and the sysfs topology come from different places "
                    "in a container or a VM, so take the core count here with a "
                    "grain of salt"
                ),
            }
        )

    if smt_state == "off":
        siblings = cpuinfo.get("siblings")
        cores = cpuinfo.get("cpu_cores")
        action = "enable SMT in the BIOS, or drop 'nosmt' from the kernel command line"
        if siblings and cores:
            action += " (the kernel reports {0} siblings over {1} cores)".format(
                siblings, cores
            )
        findings.append(
            {
                "kind": "smt_off",
                "restorable": "bios_or_kernel",
                "detail": "only one thread per core is visible",
                "action": action,
            }
        )

    kinds = [finding["kind"] for finding in findings]
    verdict = None
    for kind in VERDICT_PRIORITY:
        if kind in kinds:
            verdict = kind
            break
    if verdict is None:
        verdict = "unknown" if "topology_mismatch" in kinds else "complete"

    summaries = {
        "complete": "every core the platform exposes is online",
        "offline_cpus": "{0} CPU(s) are offline and can be brought back".format(
            len(offline)
        ),
        "parked_cores": "{0} core(s) are parked and can be woken up".format(
            parked_cores or len(parked)
        ),
        "missing_cores": "the firmware never enumerated some cores",
        "smt_off": "SMT is switched off",
        "unknown": "the CPU list and the topology disagree",
    }

    return {
        "verdict": verdict,
        "summary": summaries.get(str(verdict), ""),
        "model": topology.get("model"),
        "cores_visible": topology.get("cores_visible"),
        "cores_enumerated": topology.get("cores_enumerated"),
        "threads_visible": topology.get("threads_visible"),
        "threads_per_core": topology.get("threads_per_core"),
        "smt_active": topology.get("smt_active"),
        "offline_cpus": offline,
        "parked": parked,
        "parked_cores": parked_cores,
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
        old = ctx.read_text(path)
        old_value = (old or "0").strip()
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
        ctx.record({"type": "file", "path": path, "old": old_value, "new": "1"})
        ctx.changed("cpu{0} is online again".format(cpu))
        touched = True
    return touched


def unpark_cores(ctx: Context) -> bool:
    """Stop the operating system from parking cores.

    On Windows the parked cores are the ones that make a game look like
    it is running on a quarter of the chip. Linux parks nothing, so
    there is nothing to do there.
    """
    if not ctx.is_windows:
        ctx.skip("cores: this platform does not park cores")
        return False
    return windows.unpark_cores(ctx)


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


def recover(
    ctx: Context,
    register: Optional[int] = None,
    force: bool = False,
    bus: Optional[ConfigBus] = None,
) -> Dict[str, object]:
    """Walk the ladder of core restorations and report what came back.

    The order is the order of cost: an offline CPU is cheap and safe,
    waking a parked core only changes a power plan setting, and the SMU
    mask is last because it needs an explicit address, an explicit
    flag and a power cycle to undo.
    """
    before = read_topology(ctx)
    offline_before = list(before.get("offline_cpus") or [])  # type: ignore[arg-type]
    parked_before = list(before.get("parked") or [])  # type: ignore[arg-type]
    parked_cores_before = int(before.get("parked_cores") or 0)

    result: Dict[str, object] = {
        "offline_cpus": [],
        "parked_cores": [],
        "mask_written": False,
        "mask_register": register,
        "changed": False,
    }

    if offline_before:
        if enable_offline(ctx):
            after = read_topology(ctx)
            recovered = [
                cpu
                for cpu in offline_before
                if cpu not in list(after.get("offline_cpus") or [])  # type: ignore[arg-type]
            ]
            result["offline_cpus"] = recovered
            if recovered:
                result["changed"] = True

    if parked_before or parked_cores_before:
        if unpark_cores(ctx):
            result["parked_cores"] = parked_before
            result["changed"] = True

    if register is not None:
        if unlock_cores_via_smn(ctx, register, force=force, bus=bus):
            result["mask_written"] = True
            result["changed"] = True

    return result


def render_recovery(result: Dict[str, object]) -> str:
    """One line summary of what a recovery run brought back."""
    parts: List[str] = []
    offline = list(result.get("offline_cpus") or [])  # type: ignore[arg-type]
    parked = list(result.get("parked_cores") or [])  # type: ignore[arg-type]
    if offline:
        parts.append(
            "{0} CPU(s) are online again".format(len(offline))
        )
    if parked:
        parts.append(
            "{0} parked core(s) were released".format(len(parked))
        )
    if result.get("mask_written"):
        parts.append("the SMU core mask was written")
    if not parts:
        return "nothing could be recovered on this machine"
    return ", ".join(parts)
