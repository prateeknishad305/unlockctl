"""Model Specific Register access.

Two backends are provided:

* DevMsr - talks to /dev/cpu/N/msr directly (the "msr" kernel module).
  Reading needs the module loaded; writing additionally needs
  msr.allow_writes=on on kernels 5.9 and newer.
* BinsMsr - shells out to rdmsr/wrmsr from msr-tools.

Both raise MsrError so callers can degrade gracefully when the kernel
refuses access (a very common case on a locked-down machine).
"""

from __future__ import annotations

import os
import struct
from typing import List, Optional

from . import util

# --- Intel ---------------------------------------------------------------
MSR_IA32_PERF_CTL = 0x199
MSR_IA32_MISC_ENABLE = 0x1A0
MSR_RAPL_POWER_UNIT = 0x606
MSR_PKG_POWER_LIMIT = 0x610
MSR_PKG_POWER_INFO = 0x612
MSR_TURBO_RATIO_LIMIT = 0x1AD
MSR_TURBO_ACTIVATION_RATIO = 0x1AE

# IA32_MISC_ENABLE (0x1A0), bit 38: set = turbo mode disabled by firmware.
MISC_ENABLE_TURBO_DISABLE = 1 << 38

# MSR_TURBO_RATIO_LIMIT (0x1AD): one byte of ratio per logical CPU.
TURBO_RATIO_LOCK = 1 << 63

# MSR_TURBO_ACTIVATION_RATIO (0x1AE): MAX_NON_TURBO_RATIO in bits 7:0.
ACTIVATION_RATIO_MASK = 0xFF
ACTIVATION_RATIO_LOCK = 1 << 8

# MSR_PKG_POWER_LIMIT (0x610), Skylake-X and newer layout. This mirrors
# drivers/powercap/intel_rapl_msr.c in the Linux kernel.
RAPL_PL1_MASK = (1 << 15) - 1
RAPL_PL1_ENABLE = 1 << 15
RAPL_PL1_CLAMP = 1 << 16
RAPL_PL1_WINDOW_MASK = 0xFE0000
RAPL_PL1_WINDOW_SHIFT = 17
RAPL_PL2_MASK = 0x7FFF00000000
RAPL_PL2_SHIFT = 32
RAPL_PL2_ENABLE = 1 << 47
RAPL_PL2_CLAMP = 1 << 48
RAPL_PL2_WINDOW_MASK = 0xFE000000000000
RAPL_PL2_WINDOW_SHIFT = 49
RAPL_LOCK = 1 << 63

# MSR_RAPL_POWER_UNIT (0x606).
RAPL_POWER_UNIT_MASK = 0xF
RAPL_TIME_UNIT_MASK = 0xF0000
RAPL_TIME_UNIT_SHIFT = 16

# --- AMD -----------------------------------------------------------------
MSR_AMD_HWCR = 0xC0010015
MSR_AMD_PSTATE_CTL = 0xC0010062
MSR_AMD_PSTATE_STAT = 0xC0010063
MSR_AMD_PSTATE_DEF0 = 0xC0010064

# HWCR (0xC0010015) bit 25 = CpbDis: core performance boost disable.
# 1 = boost disabled. Documented in the AMD Family 17h OSRR.
HWCR_CPB_DISABLE = 1 << 25

# PSTATE_STAT (0xC0010063) bits 2:0 = current P-state.
PSTATE_STAT_MASK = 0x7


class MsrError(Exception):
    """Raised when an MSR cannot be read or written."""


class DevMsr:
    """MSR access through /dev/cpu/N/msr."""

    def __init__(self, cpu: int = 0) -> None:
        self.cpu = cpu
        self.path = "/dev/cpu/{0}/msr".format(cpu)

    def read(self, msr: int) -> int:
        try:
            fd = os.open(self.path, os.O_RDONLY)
        except OSError as exc:
            raise MsrError("open {0}: {1}".format(self.path, exc))
        try:
            data = os.pread(fd, 8, msr)
        except OSError as exc:
            raise MsrError("read msr 0x{0:x}: {1}".format(msr, exc))
        finally:
            os.close(fd)
        if len(data) != 8:
            raise MsrError("short read on msr 0x{0:x}".format(msr))
        return struct.unpack("<Q", data)[0]

    def write(self, msr: int, value: int) -> None:
        try:
            fd = os.open(self.path, os.O_RDWR)
        except OSError as exc:
            raise MsrError("open {0} for write: {1}".format(self.path, exc))
        try:
            os.pwrite(fd, struct.pack("<Q", value & 0xFFFFFFFFFFFFFFFF), msr)
        except OSError as exc:
            raise MsrError("write msr 0x{0:x}: {1}".format(msr, exc))
        finally:
            os.close(fd)


class BinsMsr:
    """MSR access through the rdmsr/wrmsr binaries of msr-tools."""

    def __init__(self, cpu: int = 0) -> None:
        self.cpu = cpu

    def read(self, msr: int) -> int:
        rc, out, err = util.run(["rdmsr", "-p", str(self.cpu), hex(msr)])
        if rc != 0:
            raise MsrError("rdmsr failed: {0}".format(err.strip() or out.strip()))
        try:
            return int(out.strip().split()[0], 16)
        except (ValueError, IndexError):
            raise MsrError("unparsable rdmsr output: {0!r}".format(out))

    def write(self, msr: int, value: int) -> None:
        rc, out, err = util.run(
            ["wrmsr", "-p", str(self.cpu), hex(msr), hex(value & 0xFFFFFFFFFFFFFFFF)]
        )
        if rc != 0:
            raise MsrError("wrmsr failed: {0}".format(err.strip() or out.strip()))


def open_msr(cpu: int = 0):
    """Return the best available MSR backend."""
    if os.path.exists("/dev/cpu/{0}/msr".format(cpu)):
        return DevMsr(cpu)
    if util.which("rdmsr"):
        return BinsMsr(cpu)
    raise MsrError(
        "no MSR access: load the msr module (modprobe msr) or install msr-tools"
    )


def writes_allowed() -> Optional[bool]:
    """Whether the kernel permits userspace MSR writes."""
    raw = util.read_text("/sys/module/msr/parameters/allow_writes")
    if raw is None:
        return None
    return raw.strip() in ("1", "on", "ON", "Y", "y")


def power_unit(msr) -> float:
    """Watts per RAPL power-unit LSB."""
    value = msr.read(MSR_RAPL_POWER_UNIT)
    unit = value & RAPL_POWER_UNIT_MASK
    if unit == 0:
        raise MsrError("bogus RAPL power unit 0x{0:x}".format(value))
    return 1.0 / (1 << unit)


def pkg_power_info(msr) -> dict:
    """Decode MSR_PKG_POWER_INFO (0x612): TDP and maximum package power."""
    value = msr.read(MSR_PKG_POWER_INFO)
    unit = power_unit(msr)
    tdp = (value & 0x7FFF) * unit
    max_power = ((value >> 32) & 0x7FFF) * unit
    return {"raw": value, "tdp_watts": tdp, "max_power_watts": max_power}


def decode_rapl_limits(msr) -> dict:
    """Decode MSR_PKG_POWER_LIMIT (0x610) into PL1/PL2."""
    value = msr.read(MSR_PKG_POWER_LIMIT)
    unit = power_unit(msr)
    pl1 = (value & RAPL_PL1_MASK) * unit
    pl2 = ((value >> RAPL_PL2_SHIFT) & 0x7FFF) * unit
    window1 = (value & RAPL_PL1_WINDOW_MASK) >> RAPL_PL1_WINDOW_SHIFT
    window2 = (value & RAPL_PL2_WINDOW_MASK) >> RAPL_PL2_WINDOW_SHIFT
    return {
        "raw": value,
        "pl1_watts": pl1,
        "pl2_watts": pl2,
        "pl1_enabled": bool(value & RAPL_PL1_ENABLE),
        "pl2_enabled": bool(value & RAPL_PL2_ENABLE),
        "pl1_clamp": bool(value & RAPL_PL1_CLAMP),
        "pl2_clamp": bool(value & RAPL_PL2_CLAMP),
        "pl1_window_raw": window1,
        "pl2_window_raw": window2,
        "locked": bool(value & RAPL_LOCK),
        "power_unit": unit,
    }


def encode_rapl_limits(
    current: int,
    pl1_watts: Optional[float] = None,
    pl2_watts: Optional[float] = None,
    pl1_window: Optional[int] = None,
    pl2_window: Optional[int] = None,
    unit: Optional[float] = None,
    lock: bool = False,
) -> int:
    """Build a new MSR_PKG_POWER_LIMIT value, preserving untouched fields."""
    if unit is None:
        raise MsrError("power unit required to encode RAPL limits")
    value = current & ~(RAPL_PL1_MASK | RAPL_PL2_MASK | RAPL_LOCK)
    if pl1_watts is not None:
        value |= int(round(pl1_watts / unit)) & RAPL_PL1_MASK
        value |= RAPL_PL1_ENABLE
    if pl2_watts is not None:
        value |= (int(round(pl2_watts / unit)) & 0x7FFF) << RAPL_PL2_SHIFT
        value |= RAPL_PL2_ENABLE
    if pl1_window is not None:
        value &= ~RAPL_PL1_WINDOW_MASK
        value |= (pl1_window & 0x7F) << RAPL_PL1_WINDOW_SHIFT
    if pl2_window is not None:
        value &= ~RAPL_PL2_WINDOW_MASK
        value |= (pl2_window & 0x7F) << RAPL_PL2_WINDOW_SHIFT
    if lock:
        value |= RAPL_LOCK
    return value


def turbo_ratios(msr) -> List[int]:
    """Per-logical-CPU turbo ratios from MSR_TURBO_RATIO_LIMIT (0x1AD)."""
    value = msr.read(MSR_TURBO_RATIO_LIMIT)
    return [(value >> (8 * i)) & 0xFF for i in range(8)]


def turbo_ratio_locked(msr) -> bool:
    return bool(msr.read(MSR_TURBO_RATIO_LIMIT) & TURBO_RATIO_LOCK)


def max_non_turbo_ratio(msr) -> int:
    value = msr.read(MSR_TURBO_ACTIVATION_RATIO)
    return value & ACTIVATION_RATIO_MASK
