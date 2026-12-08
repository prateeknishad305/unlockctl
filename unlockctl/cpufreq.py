"""cpufreq / driver level CPU knobs.

These are the same knobs every tuning GUI touches, and they are the ones
that actually cap sustained clock speed in games: the governor and the
energy-performance hint decide how aggressively the core is allowed to
boost, and "boost" / "no_turbo" decide whether boost is allowed at all.
"""

from __future__ import annotations

import os
from typing import List, Optional

from . import util
from .context import Context

CPU_ROOT = "/sys/devices/system/cpu"


def policy_dirs(ctx: Context) -> List[str]:
    """cpufreq policy directories (one per CPU policy, not per core)."""
    out = []
    for name in util.listdir(CPU_ROOT, ctx.root):
        if not name.startswith("cpu") or not name[3:].isdigit():
            continue
        path = "{0}/{1}/cpufreq".format(CPU_ROOT, name)
        if util.exists(path, ctx.root):
            out.append(path)
    return sorted(set(out))


def _write(ctx: Context, path: str, value: str, label: str) -> bool:
    old = ctx.read_text(path)
    if old is None:
        ctx.skip("{0}: {1} not present".format(label, path))
        return False
    if old.strip() == value.strip():
        ctx.ok("{0}: already {1}".format(label, value))
        return False
    if ctx.dry_run:
        ctx.note("would set {0} = {1} (was {2})".format(path, value, old))
        return True
    ok, err = util.write_text_err(path, value, ctx.root)
    if not ok:
        ctx.error("{0}: cannot set {1} ({2})".format(label, path, err))
        return False
    new = ctx.read_text(path)
    if new is None or new.strip() != value.strip():
        ctx.error("{0}: write to {1} did not stick".format(label, path))
        return False
    ctx.record({"type": "file", "path": path, "old": old, "new": value.strip()})
    ctx.changed("{0}: {1} -> {2}".format(label, path, value))
    return True


def set_governor(ctx: Context, governor: str = "performance") -> bool:
    """Set the scaling governor on every policy."""
    dirs = policy_dirs(ctx)
    if not dirs:
        ctx.unsupported("cpufreq: no cpufreq policies found")
        return False
    touched = False
    for path in dirs:
        avail = ctx.read_text(path + "/scaling_available_governors") or ""
        if governor not in avail.split():
            ctx.skip("governor '{0}' not offered by {1}".format(governor, path))
            continue
        touched = _write(ctx, path + "/scaling_governor", governor, "governor") or touched
    return touched


def set_epp(ctx: Context, epp: str = "performance") -> bool:
    """Set the energy-performance hint (intel_pstate / amd-pstate)."""
    touched = False
    for path in policy_dirs(ctx):
        avail = ctx.read_text(path + "/energy_performance_available_preferences") or ""
        if epp not in avail.split():
            continue
        touched = _write(ctx, path + "/energy_performance_preference", epp, "epp") or touched
    return touched


def set_boost(ctx: Context, enable: bool = True) -> bool:
    """Enable or disable CPU boost globally."""
    path = CPU_ROOT + "/cpufreq/boost"
    value = "1" if enable else "0"
    return _write(ctx, path, value, "boost")


def set_no_turbo(ctx: Context, enable: bool = False) -> bool:
    """intel_pstate only: clear the no_turbo flag so turbo states are usable."""
    path = CPU_ROOT + "/intel_pstate/no_turbo"
    if not util.exists(path, ctx.root):
        return False
    value = "1" if enable else "0"
    return _write(ctx, path, value, "no_turbo")


def read_state(ctx: Context) -> dict:
    """Collect the current governor / EPP / boost state for reporting."""
    dirs = policy_dirs(ctx)
    governors = set()
    epps = set()
    for path in dirs:
        gov = ctx.read_text(path + "/scaling_governor")
        if gov:
            governors.add(gov)
        epp = ctx.read_text(path + "/energy_performance_preference")
        if epp:
            epps.add(epp)
    return {
        "governors": sorted(governors),
        "epps": sorted(epps),
        "boost": ctx.read_text(CPU_ROOT + "/cpufreq/boost"),
        "no_turbo": ctx.read_text(CPU_ROOT + "/intel_pstate/no_turbo"),
        "policies": len(dirs),
    }
