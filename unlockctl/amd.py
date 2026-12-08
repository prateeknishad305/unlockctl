"""AMD CPU caps.

Two things are handled here:

* HWCR bit 25 (CpbDis) on MSR 0xC0010015. When firmware or a driver sets
  it, the CPU drops to the highest non-boosted P-state and stays there.
* The P-state limit MSR 0xC0010061 (CurPstateLimit), which some platforms
  use to stop the core from entering P0.

AMD's "eco mode" (PPT/TDC/EDC) is not an MSR. It lives in the SMU and can
only be changed through an SMU client such as RyzenAdj or CoreCtrl, so
this tool reports it instead of pretending it can lift it.
"""

from __future__ import annotations

from typing import Optional

from . import msr, util
from .context import Context


def _open_msr(ctx: Context, cpu: int = 0):
    if not ctx.allow_msr_write:
        ctx.unsupported("raw MSR access disabled (pass --allow-msr-write to enable)")
        return None
    try:
        return msr.open_msr(cpu)
    except msr.MsrError as exc:
        ctx.error("MSR access failed on cpu{0}: {1}".format(cpu, exc))
        return None


def read_state(ctx: Context) -> dict:
    """Read HWCR / P-state information for reporting."""
    out: dict = {}
    try:
        handle = msr.open_msr(0)
    except msr.MsrError as exc:
        out["error"] = str(exc)
        return out
    try:
        hwcr = handle.read(msr.MSR_AMD_HWCR)
        out["hwcr"] = hwcr
        out["cpb_disabled"] = bool(hwcr & msr.HWCR_CPB_DISABLE)
        stat = handle.read(msr.MSR_AMD_PSTATE_STAT)
        out["current_pstate"] = stat & msr.PSTATE_STAT_MASK
        def0 = handle.read(msr.MSR_AMD_PSTATE_DEF0)
        out["pstate0_fid"] = def0 & 0xFF
        out["pstate0_did"] = (def0 >> 8) & 0x3F
        out["pstate0_vid"] = (def0 >> 14) & 0xFF
        out["pstate0_enabled"] = bool(def0 & (1 << 63))
    except msr.MsrError as exc:
        out["error"] = str(exc)
    return out


def enable_cpb(ctx: Context) -> bool:
    """Clear HWCR[CpbDis] on every online CPU."""
    if not ctx.allow_msr_write:
        ctx.unsupported("raw MSR access disabled (pass --allow-msr-write to enable)")
        return False

    touched = False
    for cpu in util.online_cpus(ctx.root):
        handle = _open_msr(ctx, cpu)
        if handle is None:
            return touched
        try:
            hwcr = handle.read(msr.MSR_AMD_HWCR)
        except msr.MsrError as exc:
            ctx.error("cpu{0}: reading HWCR failed: {1}".format(cpu, exc))
            continue
        if not hwcr & msr.HWCR_CPB_DISABLE:
            continue
        new = hwcr & ~msr.HWCR_CPB_DISABLE
        if ctx.dry_run:
            ctx.note("would clear HWCR[CpbDis] on cpu{0}".format(cpu))
            touched = True
            continue
        try:
            handle.write(msr.MSR_AMD_HWCR, new)
        except msr.MsrError as exc:
            ctx.error("cpu{0}: clearing HWCR[CpbDis] failed: {1}".format(cpu, exc))
            continue
        ctx.record({"type": "msr", "cpu": cpu, "msr": msr.MSR_AMD_HWCR, "old": hwcr, "new": new})
        ctx.changed("cpu{0}: HWCR[CpbDis] cleared (core performance boost re-enabled)".format(cpu))
        touched = True
    return touched


def unlock_pstate_limit(ctx: Context) -> bool:
    """Allow P0 by clearing CurPstateLimit on MSR 0xC0010061.

    Experimental: the semantics of this MSR differ between families, so
    the value is read back and verified before it is reported as done.
    """
    handle = _open_msr(ctx)
    if handle is None:
        return False
    try:
        value = handle.read(0xC0010061)
    except msr.MsrError as exc:
        ctx.error("reading MSR 0xC0010061 failed: {0}".format(exc))
        return False
    current = value & 0x7
    if current == 0:
        ctx.ok("MSR 0xC0010061: P0 already allowed")
        return False
    new = value & ~0x7
    if ctx.dry_run:
        ctx.note("would clear CurPstateLimit on MSR 0xC0010061")
        return True
    try:
        handle.write(0xC0010061, new)
    except msr.MsrError as exc:
        ctx.error("writing MSR 0xC0010061 failed: {0}".format(exc))
        return False
    check = handle.read(0xC0010061)
    if check & 0x7 != 0:
        ctx.error("MSR 0xC0010061: write did not stick (locked by firmware)")
        return False
    ctx.record({"type": "msr", "msr": 0xC0010061, "old": value, "new": new})
    ctx.changed("MSR 0xC0010061: CurPstateLimit {0} -> 0 (P0 allowed)".format(current))
    return True
