"""Intel CPU caps.

What actually caps an Intel CPU's speed:

* PL1 / PL2, the package power limits (MSR 0x610). Laptop firmware often
  ships PL1=15W..28W, which throttles the core long before the silicon
  would stop boosting. The kernel exposes them through the powercap
  sysfs interface, which is the supported path and needs no raw MSR
  access. The maximum the silicon allows is published alongside each
  constraint as constraint_X_max_power_uw.
* The turbo ratio limits (MSR 0x1AD / 0x1AE) and the IA32_MISC_ENABLE
  "turbo disable" bit (MSR 0x1A0 bit 38).
* The cpufreq governor / energy-performance hint, handled in cpufreq.py.

When the firmware locked the RAPL register, the kernel refuses the write
with EIO. This tool reports that as "locked" instead of pretending it
worked, because a locked limit can only be freed from the BIOS/UEFI.
"""

from __future__ import annotations

from typing import List, Optional

from . import msr, util
from .context import Context

POWERCAP = "/sys/class/powercap"


def _rapl_package_zones(ctx: Context) -> List[str]:
    """Package-level RAPL zones (intel-rapl:N, not the per-domain ones)."""
    zones = []
    for name in util.listdir(POWERCAP, ctx.root):
        if not name.startswith("intel-rapl:"):
            continue
        suffix = name.split("intel-rapl:", 1)[1]
        if ":" in suffix:
            continue  # sub domain such as intel-rapl:0:0
        path = "{0}/{1}".format(POWERCAP, name)
        if (ctx.read_text(path + "/name") or "").strip() == "package":
            zones.append(path)
    return sorted(zones)


def read_limits(ctx: Context) -> List[dict]:
    """Read PL1/PL2 of every package from the powercap sysfs."""
    out = []
    for zone in _rapl_package_zones(ctx):
        info = {"zone": zone}
        for idx, key in ((0, "pl1"), (1, "pl2")):
            limit = ctx.read_text("{0}/constraint_{1}_power_limit_uw".format(zone, idx))
            if limit is None:
                continue
            name = ctx.read_text("{0}/constraint_{1}_name".format(zone, idx))
            maximum = ctx.read_text("{0}/constraint_{1}_max_power_uw".format(zone, idx))
            minimum = ctx.read_text("{0}/constraint_{1}_min_power_uw".format(zone, idx))
            info[key] = {
                "name": (name or "").strip(),
                "watts": int(limit) / 1e6,
                "max_watts": int(maximum) / 1e6 if maximum is not None else None,
                "min_watts": int(minimum) / 1e6 if minimum is not None else None,
            }
        out.append(info)
    return out


def apply_power_limits(
    ctx: Context,
    pl1: Optional[float] = None,
    pl2: Optional[float] = None,
    lock: bool = False,
) -> bool:
    """Raise PL1/PL2 up to what the hardware reports as allowed.

    pl1 / pl2 are optional overrides in watts. Without them the limit the
    hardware publishes (constraint_X_max_power_uw) is used.
    """
    zones = read_limits(ctx)
    if not zones:
        ctx.unsupported("intel-rapl: no powercap package zone found")
        return False

    touched = False
    for zone in zones:
        zone_path = zone["zone"]
        for idx, key, override in ((1, "pl2", pl2), (0, "pl1", pl1)):
            cur = zone.get(key)
            if cur is None:
                continue
            target = override if override is not None else cur.get("max_watts")
            if target is None:
                ctx.skip(
                    "{0} {1}: the hardware publishes no maximum".format(zone_path, key.upper())
                )
                continue
            if cur.get("min_watts") is not None and target < cur["min_watts"]:
                ctx.skip(
                    "{0} {1}: {2:.2f} W is below the hardware minimum".format(
                        zone_path, key.upper(), target
                    )
                )
                continue
            if target <= cur["watts"] + 0.001:
                ctx.ok(
                    "{0} {1}: already {2:.2f} W".format(zone_path, key.upper(), cur["watts"])
                )
                continue

            path = "{0}/constraint_{1}_power_limit_uw".format(zone_path, idx)
            value = str(int(round(target * 1e6)))
            old = ctx.read_text(path)
            if ctx.dry_run:
                ctx.note(
                    "would set {0} = {1:.2f} W (was {2:.2f} W)".format(path, target, cur["watts"])
                )
                touched = True
                continue

            ok, err = util.write_text_err(path, value, ctx.root)
            if not ok:
                if "locked" in err:
                    ctx.error(
                        "{0} {1}: locked by firmware ({2}); a BIOS/UEFI change is "
                        "needed to free it".format(zone_path, key.upper(), err)
                    )
                else:
                    ctx.error(
                        "{0} {1}: cannot set the limit ({2})".format(zone_path, key.upper(), err)
                    )
                continue

            new = ctx.read_text(path)
            if new is None or int(new) < int(value) - 1000:
                ctx.error(
                    "{0} {1}: the write did not stick (read back {2})".format(
                        zone_path, key.upper(), new
                    )
                )
                continue
            ctx.record({"type": "file", "path": path, "old": old, "new": value})
            ctx.changed(
                "{0} {1}: {2:.2f} W -> {3:.2f} W".format(
                    zone_path, key.upper(), cur["watts"], target
                )
            )
            touched = True

    if lock:
        _lock_rapl(ctx)
    return touched


def _lock_rapl(ctx: Context) -> None:
    """Set the RAPL lock bit so the firmware cannot lower the limit again.

    Some firmware resets PL1/PL2 during a resume or a GPU activity spike.
    Locking the register keeps the new value in place. The bit is only
    settable through the raw MSR.
    """
    handle = _open_msr(ctx)
    if handle is None:
        return
    try:
        current = handle.read(msr.MSR_PKG_POWER_LIMIT)
        if current & msr.RAPL_LOCK:
            ctx.ok("MSR 0x610: the RAPL register is already locked")
            return
        new = current | msr.RAPL_LOCK
        if ctx.dry_run:
            ctx.note("would set the lock bit in MSR 0x610")
            return
        handle.write(msr.MSR_PKG_POWER_LIMIT, new)
    except msr.MsrError as exc:
        ctx.error("cannot lock MSR 0x610: {0}".format(exc))
        return
    ctx.record({"type": "msr", "msr": msr.MSR_PKG_POWER_LIMIT, "old": current, "new": new})
    ctx.changed("MSR 0x610: lock bit set, the firmware can no longer lower PL1/PL2")


def _open_msr(ctx: Context):
    if not ctx.allow_msr_write:
        ctx.unsupported("raw MSR access disabled (pass --allow-msr-write to enable)")
        return None
    try:
        return msr.open_msr(0)
    except msr.MsrError as exc:
        ctx.error("MSR access failed: {0}".format(exc))
        return None


def read_turbo(ctx: Context) -> dict:
    """Read turbo ratio limits and the firmware turbo-disable bit."""
    out: dict = {}
    try:
        handle = msr.open_msr(0)
    except msr.MsrError as exc:
        out["error"] = str(exc)
        return out
    try:
        ratios = msr.turbo_ratios(handle)
        out["turbo_ratios"] = ratios
        out["max_turbo_ratio"] = max(ratios) if ratios else None
        out["turbo_ratio_locked"] = msr.turbo_ratio_locked(handle)
        out["max_non_turbo_ratio"] = msr.max_non_turbo_ratio(handle)
        misc = handle.read(msr.MSR_IA32_MISC_ENABLE)
        out["turbo_disabled_by_firmware"] = bool(misc & msr.MISC_ENABLE_TURBO_DISABLE)
    except msr.MsrError as exc:
        out["error"] = str(exc)
    return out


def unlock_turbo(ctx: Context) -> bool:
    """Clear the firmware turbo-disable bit and raise the max non-turbo ratio.

    The turbo ratio table itself (MSR 0x1AD) is read-only on locked CPUs;
    only the non-turbo ceiling in 0x1AE is writable on most of them.
    """
    handle = _open_msr(ctx)
    if handle is None:
        return False

    touched = False
    try:
        misc = handle.read(msr.MSR_IA32_MISC_ENABLE)
        if misc & msr.MISC_ENABLE_TURBO_DISABLE:
            new = misc & ~msr.MISC_ENABLE_TURBO_DISABLE
            if ctx.dry_run:
                ctx.note("would clear the turbo-disable bit in MSR 0x1A0")
                touched = True
            else:
                try:
                    handle.write(msr.MSR_IA32_MISC_ENABLE, new)
                except msr.MsrError as exc:
                    ctx.error("clearing the MSR 0x1A0 turbo-disable bit failed: {0}".format(exc))
                else:
                    ctx.record(
                        {"type": "msr", "msr": msr.MSR_IA32_MISC_ENABLE, "old": misc, "new": new}
                    )
                    ctx.changed("MSR 0x1A0: firmware turbo-disable bit cleared")
                    touched = True
        else:
            ctx.ok("MSR 0x1A0: turbo is not disabled by the firmware")

        ratios = msr.turbo_ratios(handle)
        ceiling = msr.max_non_turbo_ratio(handle)
        top = max(ratios) if ratios else 0
        if top and ceiling < top:
            value = handle.read(msr.MSR_TURBO_ACTIVATION_RATIO)
            new = (value & ~msr.ACTIVATION_RATIO_MASK) | (top & msr.ACTIVATION_RATIO_MASK)
            if ctx.dry_run:
                ctx.note(
                    "would raise the max non-turbo ratio {0} -> {1} (MSR 0x1AE)".format(ceiling, top)
                )
                touched = True
            else:
                try:
                    handle.write(msr.MSR_TURBO_ACTIVATION_RATIO, new)
                except msr.MsrError as exc:
                    ctx.error("writing MSR 0x1AE failed: {0}".format(exc))
                else:
                    ctx.record(
                        {"type": "msr", "msr": msr.MSR_TURBO_ACTIVATION_RATIO, "old": value, "new": new}
                    )
                    ctx.changed("MSR 0x1AE: max non-turbo ratio {0} -> {1}".format(ceiling, top))
                    touched = True
        elif top:
            ctx.ok("MSR 0x1AE: the max non-turbo ratio is already {0}".format(ceiling))
    except msr.MsrError as exc:
        ctx.error("MSR read failed: {0}".format(exc))
    return touched
