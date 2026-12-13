"""Windows backend: the power plan, and the cores Windows parks.

Linux reaches the CPU through cpufreq, model specific registers and the
SMU. Windows has none of those. What it has is the power plan, and the
power plan is where the caps that matter to a player live:

* PERFEPP        - the energy performance preference, the Windows twin
                   of the Linux energy performance hint. 0 is
                   "performance".
* PERFBOOSTMODE  - aggressive boost, the Windows twin of cpufreq/boost.
* PROCTHROTTLEMIN / PROCTHROTTLEMAX - the minimum and the maximum
                   processor state, in percent. 100 keeps the core at
                   full speed instead of letting it drop to base clock.
* CPMINCORES     - the minimum number of cores that stay out of the
                   parking state. Windows parks idle cores, and a game
                   that only ever touches four of them sees the rest as
                   asleep. Setting this to 0 stops the parking.

The NVIDIA backend is shared with Linux, because nvidia-smi ships for
Windows too. The AMD SMU backend is shared as well, because RyzenAdj
ships a ryzenadj.exe.

What Windows does not have: /dev/cpu/N/msr, so no raw MSR writes, no
RAPL limits through powercap, and no SMN, so no SMU core mask. Those are
reported as unavailable rather than quietly skipped, because "the tool
did nothing" and "the tool cannot do that here" are different things.
"""

from __future__ import annotations

import ctypes
import re
import struct
from typing import Dict, List, Optional, Tuple

from .context import Context

POWERCFG = "powercfg"
SUB_PROCESSOR = "SUB_PROCESSOR"
SCHEME_CURRENT = "SCHEME_CURRENT"

# The processor subgroup settings unlockctl touches: the GUID (for
# powercfg, which accepts either), the value a player wants, and a
# label for the report.
SETTINGS: Dict[str, Dict[str, object]] = {
    "PERFEPP": {
        "guid": "36687f81-984f-4e95-bc4f-d1c5319c6b43",
        "value": 0,
        "label": "energy performance preference",
    },
    "PERFBOOSTMODE": {
        "guid": "2b719b7c-7c91-4971-828a-e9b491c8ec5f",
        "value": 2,
        "label": "boost mode",
    },
    "PROCTHROTTLEMIN": {
        "guid": "bc5032f7-23e5-4960-96da-7abcc2467d31",
        "value": 100,
        "label": "minimum processor state",
    },
    "PROCTHROTTLEMAX": {
        "guid": "be337238-0d82-4146-a960-4f3749d470c3",
        "value": 100,
        "label": "maximum processor state",
    },
    "CPMINCORES": {
        "guid": "893dee8e-2bef-41e0-89c3-b55d7e7c9ac3",
        "value": 0,
        "label": "minimum unparked cores",
    },
}

# The settings that belong to the CPU performance group, in the order
# they are applied. CPMINCORES is handled separately because it is the
# core recovery path, not a performance knob.
PERFORMANCE_SETTINGS = ("PERFEPP", "PERFBOOSTMODE", "PROCTHROTTLEMIN", "PROCTHROTTLEMAX")

_SCHEME = re.compile(r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})")
_INDEX = re.compile(r"0x([0-9a-fA-F]+)")


def available(ctx: Context) -> bool:
    """Whether powercfg answers on this machine."""
    rc, _, _ = ctx.run([POWERCFG, "/list"])
    return rc == 0


def list_schemes(ctx: Context) -> List[Dict[str, str]]:
    """The power plans this machine has, with their GUIDs."""
    rc, out, _ = ctx.run([POWERCFG, "/list"])
    if rc != 0:
        return []
    schemes: List[Dict[str, str]] = []
    for line in out.splitlines():
        match = _SCHEME.search(line)
        if not match:
            continue
        name = line[match.end():].strip()
        if name:
            schemes.append({"guid": match.group(1), "name": name})
    return schemes


def active_scheme(ctx: Context) -> Optional[str]:
    """The GUID of the power plan in use right now."""
    rc, out, _ = ctx.run([POWERCFG, "/getactivescheme"])
    if rc != 0:
        return None
    match = _SCHEME.search(out)
    return match.group(1) if match else None


def query(ctx: Context, alias: str) -> Optional[int]:
    """The current AC value of one processor setting."""
    rc, out, _ = ctx.run([POWERCFG, "/query", SCHEME_CURRENT, SUB_PROCESSOR, alias])
    if rc != 0:
        return None
    return parse_setting_value(out, alias)


def parse_setting_value(text: str, alias: str) -> Optional[int]:
    """Pull the hex value out of a "powercfg /query" answer.

    Two shapes are seen in the wild: the old
    "Current AC Power Setting Index: 0x00000001" and the table form,
    where the alias and the value share a line.
    """
    for line in text.splitlines():
        if ":" in line and "Current AC Power Setting Index" in line:
            match = _INDEX.search(line)
            if match:
                return int(match.group(1), 16)
    for line in text.splitlines():
        if alias.lower() not in line.lower():
            continue
        match = _INDEX.search(line)
        if match:
            return int(match.group(1), 16)
    return None


def set_setting(ctx: Context, alias: str, value: int) -> bool:
    """Write one processor setting and make the plan active again."""
    if ctx.dry_run:
        ctx.note("would set {0} = {1}".format(alias, value))
        return True
    rc, out, err = ctx.run(
        [POWERCFG, "/setacvalueindex", SCHEME_CURRENT, SUB_PROCESSOR, alias, str(value)]
    )
    if rc != 0:
        ctx.error(
            "powercfg: setting {0} failed: {1}".format(alias, (err or out).strip())
        )
        return False
    rc, out, err = ctx.run([POWERCFG, "/setactive", SCHEME_CURRENT])
    if rc != 0:
        ctx.error(
            "powercfg: reactivating the plan failed: {1}".format((err or out).strip())
        )
        return False
    return True


def read_state(ctx: Context) -> Dict[str, object]:
    """The current power plan state, for the status report."""
    state: Dict[str, object] = {"scheme": active_scheme(ctx), "settings": {}}
    settings = {}
    for alias in SETTINGS:
        settings[alias] = query(ctx, alias)
    state["settings"] = settings
    state["min_cores"] = settings.get("CPMINCORES")
    state["epp"] = settings.get("PERFEPP")
    state["boost_mode"] = settings.get("PERFBOOSTMODE")
    state["throttle_min"] = settings.get("PROCTHROTTLEMIN")
    state["throttle_max"] = settings.get("PROCTHROTTLEMAX")
    return state


def _apply_settings(ctx: Context, aliases: Tuple[str, ...]) -> bool:
    """Set a group of processor settings, journalling the old values."""
    if not available(ctx):
        ctx.unsupported("powercfg: powercfg does not answer on this machine")
        return False

    touched = False
    for alias in aliases:
        wanted = int(SETTINGS[alias]["value"])
        current = query(ctx, alias)
        if current == wanted:
            ctx.ok("powercfg: {0} is already {1}".format(SETTINGS[alias]["label"], wanted))
            continue
        if ctx.dry_run:
            ctx.note("would set {0} = {1}".format(alias, wanted))
            touched = True
            continue
        if not set_setting(ctx, alias, wanted):
            continue
        if current is not None:
            ctx.record(
                {
                    "type": "powercfg",
                    "alias": alias,
                    "old": current,
                    "new": wanted,
                }
            )
        ctx.changed(
            "powercfg: {0} {1} -> {2}".format(SETTINGS[alias]["label"], current, wanted)
        )
        touched = True
    return touched


def unlock_cpu(ctx: Context) -> bool:
    """Put the processor into its performance state.

    This is the Windows answer to the governor, the EPP and the boost
    switch that cpufreq offers on Linux.
    """
    return _apply_settings(ctx, PERFORMANCE_SETTINGS)


def unpark_cores(ctx: Context) -> bool:
    """Stop Windows from parking cores.

    Windows parks the cores it thinks are idle. A game that only uses
    a few of them then runs on a fraction of the chip, and the symptom
    looks exactly like a dead core. Setting the minimum number of
    unparked cores to zero keeps every core awake.
    """
    return _apply_settings(ctx, ("CPMINCORES",))


# --- the topology ------------------------------------------------------
#
# Windows has no /sys/devices/system/cpu, so the core audit reads the
# topology through the Win32 API instead.

# The layout of one SYSTEM_CPU_SET_INFORMATION record. The flag byte
# that carries "parked" sits at the same offset in both the old and the
# current version of the structure.
_CPU_SET_SIZE = 20
_CPU_SET_FLAGS_OFFSET = 19
_CPU_SET_PARKED = 0x01

# GetLogicalProcessorInformationEx relations.
_RELATION_PROCESSOR_CORE = 0
_RELATION_ALL_PROCESSORS = 0xFFFF


def parse_cpu_sets(buffer: bytes) -> List[Dict[str, object]]:
    """Parse a GetSystemCpuSetInformation buffer.

    Kept separate from the API call so it can be tested without
    Windows.
    """
    sets: List[Dict[str, object]] = []
    offset = 0
    while offset + 8 <= len(buffer):
        size = struct.unpack_from("<I", buffer, offset)[0]
        if size < _CPU_SET_SIZE or offset + size > len(buffer):
            break
        (cpu_id,) = struct.unpack_from("<I", buffer, offset + 8)
        (group,) = struct.unpack_from("<H", buffer, offset + 12)
        logical = buffer[offset + 14]
        core = buffer[offset + 15]
        flags = buffer[offset + _CPU_SET_FLAGS_OFFSET]
        sets.append(
            {
                "id": cpu_id,
                "group": group,
                "logical": logical,
                "core": core,
                "parked": bool(flags & _CPU_SET_PARKED),
            }
        )
        offset += size
    return sets


def _win32_cpu_sets() -> List[Dict[str, object]]:
    """Ask Windows which cores exist and which of them are parked."""
    if not hasattr(ctypes, "windll"):
        return []
    try:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        needed = ctypes.c_ulong(0)
        kernel32.GetSystemCpuSetInformation(
            None, 0, ctypes.byref(needed), None, 0
        )
        if not needed.value:
            return []
        buffer = ctypes.create_string_buffer(needed.value)
        ok = kernel32.GetSystemCpuSetInformation(
            ctypes.byref(buffer),
            needed,
            ctypes.byref(needed),
            None,
            0,
        )
        if not ok:
            return []
        return parse_cpu_sets(buffer.raw[: needed.value])
    except Exception:
        return []


def _win32_physical_cores() -> Optional[int]:
    """How many physical cores the machine has."""
    if not hasattr(ctypes, "windll"):
        return None
    try:
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        needed = ctypes.c_ulong(0)
        kernel32.GetLogicalProcessorInformationEx(
            _RELATION_PROCESSOR_CORE, None, 0, ctypes.byref(needed)
        )
        if not needed.value:
            return None
        buffer = ctypes.create_string_buffer(needed.value)
        ok = kernel32.GetLogicalProcessorInformationEx(
            _RELATION_PROCESSOR_CORE,
            ctypes.byref(buffer),
            needed,
            ctypes.byref(needed),
        )
        if not ok:
            return None
        return _count_physical_cores(buffer.raw[: needed.value])
    except Exception:
        return None


def _count_physical_cores(buffer: bytes) -> int:
    """Count the PROCESSOR_CORE records in the buffer."""
    offset = 0
    cores = set()
    while offset + 8 <= len(buffer):
        size = struct.unpack_from("<I", buffer, offset)[0]
        if size < 8 or offset + size > len(buffer):
            break
        group = buffer[offset + 8]
        core = buffer[offset + 10]
        cores.add((group, core))
        offset += size
    return len(cores)


def topology(ctx: Context) -> Dict[str, object]:
    """The CPU topology as Windows sees it.

    The context can carry a probe, which is how the simulator and the
    tests hand a machine over that no Windows box has.
    """
    if ctx.probe is not None:
        data = ctx.probe()
    else:
        data = {}

    cpu_sets = data.get("cpu_sets")
    if cpu_sets is None:
        cpu_sets = _win32_cpu_sets()

    logical = data.get("logical_processors")
    if logical is None:
        logical = len(cpu_sets) or None

    cores = data.get("physical_cores")
    if cores is None:
        cores = _win32_physical_cores()

    parked = data.get("parked")
    if parked is None:
        parked = [entry["logical"] for entry in cpu_sets if entry.get("parked")]

    # A core counts as parked only when every one of its threads is
    # parked. One parked thread of a two thread core is the scheduler
    # being busy, not a sleeping core.
    parked_cores = data.get("parked_cores")
    if parked_cores is None:
        parked_cores = _fully_parked_cores(cpu_sets)

    return {
        "logical_processors": logical,
        "physical_cores": cores,
        "parked": sorted(parked),
        "parked_cores": parked_cores,
        "cpu_sets": cpu_sets,
    }


def _fully_parked_cores(cpu_sets: List[Dict[str, object]]) -> int:
    """How many physical cores have every one of their threads parked."""
    by_core: Dict[Tuple[int, int], List[bool]] = {}
    for entry in cpu_sets:
        key = (int(entry.get("group") or 0), int(entry.get("core") or 0))
        by_core.setdefault(key, []).append(bool(entry.get("parked")))
    return sum(1 for states in by_core.values() if states and all(states))


REG = "reg"
_REG_PATH = "HKEY_LOCAL_MACHINE" + chr(92) + "HARDWARE" + chr(92) + "DESCRIPTION" + chr(92) + "System" + chr(92) + "CentralProcessor" + chr(92) + "0"


def _registry_value(ctx: Context, name: str) -> Optional[str]:
    """One value from the central processor key."""
    rc, out, _ = ctx.run([REG, "query", _REG_PATH, "/v", name])
    if rc != 0:
        return None
    for line in out.splitlines():
        if name.lower() in line.lower():
            _, _, rest = line.partition("REG_SZ")
            value = rest.strip() or line.split()[-1]
            return value.strip() or None
    return None


def cpu_model(ctx: Context) -> Optional[str]:
    """The marketing name of the CPU, from the registry."""
    return _registry_value(ctx, "ProcessorNameString")


def cpu_vendor(ctx: Context) -> Optional[str]:
    """The CPU vendor, from the registry."""
    return _registry_value(ctx, "VendorIdentifier")
