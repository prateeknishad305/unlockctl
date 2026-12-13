"""AMD SMU power limits, driven through RyzenAdj.

On an AMD mobile APU the power limits live in the SMU (System Management
Unit), not in any MSR. The ladder is:

    PPT LIMIT FAST   short burst      (fast-limit)
    PPT LIMIT SLOW   average          (slow-limit)
    STAPM LIMIT      long term        (stapm-limit)
    TDC / EDC        current ceilings (vrm-current / vrmmax-current)

A 15 W part such as the Ryzen 5 7520U usually ships with a long term
limit of 15 W even though the silicon is allowed to burst to 25-30 W.
That is the cap that makes the chip feel slow in a CPU bound game: it
sustains the boost for a second and then falls back.

RyzenAdj (https://github.com/FlyGoat/RyzenAdj) already knows how to talk
to the SMU on every family, so this module drives that tool instead of
re-implementing the mailbox protocol. It reads the current table with
"ryzenadj --info", applies new limits, and reads the table again to
verify that the change took.

Values in the table are printed in W, A, C and seconds, while the command
line takes mW, mA, C and seconds. The conversion is handled here.
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

from .context import Context

RYZENADJ_NAMES = ("ryzenadj", "ryzenadj_linux")
RYZENADJ_WINDOWS_NAMES = ("ryzenadj.exe", "ryzenadj")

# The parameters RyzenAdj prints that can be written back, with the unit
# the command line expects.
SETTABLE = {
    "stapm-limit": ("watt", 1000),
    "fast-limit": ("watt", 1000),
    "slow-limit": ("watt", 1000),
    "apu-slow-limit": ("watt", 1000),
    "skin-temp-limit": ("watt", 1000),
    "vrm-current": ("ampere", 1000),
    "vrmsoc-current": ("ampere", 1000),
    "vrmmax-current": ("ampere", 1000),
    "vrmsocmax-current": ("ampere", 1000),
    "psi0-current": ("ampere", 1000),
    "psi0soc-current": ("ampere", 1000),
    "tctl-temp": ("celsius", 1),
    "apu-skin-temp": ("celsius", 1),
    "dgpu-skin-temp": ("celsius", 1),
    "stapm-time": ("second", 1),
    "slow-time": ("second", 1),
}

# Parameters that exist as command line options but are not part of the
# printed table, so their current value cannot be read back.
SETTABLE_ONLY = {
    "max-gfxclk": ("megahertz", 1),
    "min-gfxclk": ("megahertz", 1),
    "max-socclk-frequency": ("megahertz", 1),
    "min-socclk-frequency": ("megahertz", 1),
    "max-fclk-frequency": ("megahertz", 1),
    "min-fclk-frequency": ("megahertz", 1),
}


def _cli_only_value(param: str, value: float) -> int:
    """Convert a value for a parameter that is not part of the table."""
    _unit, scale = SETTABLE_ONLY.get(param, ("megahertz", 1))
    return int(round(value * scale))

_POWER_PARAMS = ("stapm-limit", "fast-limit", "slow-limit", "apu-slow-limit")
_CURRENT_PARAMS = (
    "vrm-current",
    "vrmsoc-current",
    "vrmmax-current",
    "vrmsocmax-current",
    "psi0-current",
    "psi0soc-current",
)

_ROW = re.compile(r"^\|(?P<cells>.+)\|\s*$")


def find_ryzenadj(ctx: Context) -> Optional[str]:
    """Locate the ryzenadj binary.

    RyzenAdj ships a ryzenadj.exe for Windows, and it takes the same
    options, so the SMU path works on both platforms.
    """
    names = RYZENADJ_WINDOWS_NAMES if ctx.is_windows else RYZENADJ_NAMES
    for name in names:
        found = _which(ctx, name)
        if found:
            return found
    return None


def _which(ctx: Context, name: str) -> Optional[str]:
    if ctx.is_windows:
        rc, out, _ = ctx.run(["where", name])
        if rc == 0 and out.strip():
            return out.strip().splitlines()[0]
        return None

    for directory in ("/usr/local/bin", "/usr/bin", "/bin", "/opt/ryzenadj"):
        path = "{0}/{1}".format(directory, name)
        rc, _, _ = ctx.run(["test", "-x", path])
        if rc == 0:
            return path
    rc, out, _ = ctx.run(["which", name])
    if rc == 0 and out.strip():
        return out.strip().splitlines()[0]
    return None


def parse_table(text: str) -> Tuple[dict, Dict[str, dict]]:
    """Parse the "ryzenadj --info" output.

    Returns the header (CPU family, versions) and a dict of
    parameter -> {"name": ..., "value": float|None}.
    """
    header: dict = {}
    rows: Dict[str, dict] = {}

    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("CPU Family:"):
            header["cpu_family"] = stripped.split(":", 1)[1].strip()
            continue
        if stripped.startswith("SMU BIOS Interface Version:"):
            header["smu_version"] = stripped.split(":", 1)[1].strip()
            continue
        if stripped.startswith("Version:"):
            header["version"] = stripped.split(":", 1)[1].strip()
            continue
        if stripped.startswith("PM Table Version:"):
            header["pm_table"] = stripped.split(":", 1)[1].strip()
            continue

        match = _ROW.match(stripped)
        if not match:
            continue
        cells = [cell.strip().strip("*").strip() for cell in match.group("cells").split("|")]
        if len(cells) < 2:
            continue
        name, raw = cells[0], cells[1]
        param = cells[2] if len(cells) > 2 else ""
        if not name or name.lower() == "name":
            continue
        if set(name) <= set("- "):
            continue
        try:
            value: Optional[float] = float(raw)
        except ValueError:
            value = None
        if value is not None and value != value:
            # nan means the CPU does not have this metric at all
            value = None
        if param:
            rows[param] = {"name": name, "value": value, "parameter": param}
        else:
            # A reading such as "STAPM VALUE"; keep it for the report.
            for known, entry in rows.items():
                if entry["name"].replace(" VALUE", "") == name.replace(" VALUE", ""):
                    entry["reading"] = value
            rows.setdefault(name, {"name": name, "value": value, "parameter": ""})

    return header, rows


def read_table(ctx: Context) -> Tuple[Optional[dict], Dict[str, dict], str]:
    """Run "ryzenadj --info" and parse it."""
    binary = find_ryzenadj(ctx)
    if not binary:
        return None, {}, "ryzenadj not found"
    rc, out, err = ctx.run([binary, "--info"])
    if rc != 0:
        return None, {}, (err or out).strip() or "ryzenadj --info failed"
    header, rows = parse_table(out)
    if not rows:
        return header, rows, "ryzenadj --info produced no table"
    return header, rows, ""


def read_state(ctx: Context) -> dict:
    """The SMU limits, for the status report."""
    header, rows, error = read_table(ctx)
    state: dict = {"error": error} if error else {}
    if header:
        state.update(header)
    if rows:
        limits = {}
        for param, entry in rows.items():
            if param in SETTABLE:
                limits[param] = entry.get("value")
        state["limits"] = limits
        state["all"] = {p: e.get("value") for p, e in rows.items()}
    state["binary"] = find_ryzenadj(ctx)
    state["smu_module"] = _smu_module_present(ctx)
    return state


def _smu_module_present(ctx: Context) -> bool:
    for path in ("/sys/module/ryzen_smu", "/sys/module/ryzenadj_smu"):
        rc, _, _ = ctx.run(["test", "-d", path])
        if rc == 0:
            return True
    return False


def _cli_value(param: str, value: float) -> int:
    """Convert a table value into the unit the command line wants."""
    unit, scale = SETTABLE.get(param, ("watt", 1000))
    return int(round(value * scale))


def build_plan(
    rows: Dict[str, dict],
    ppt_watts: Optional[float] = None,
    tdc_amps: Optional[float] = None,
    edc_amps: Optional[float] = None,
    tctl_temp: Optional[float] = None,
    gfxclk_mhz: Optional[float] = None,
) -> List[Tuple[str, int, Optional[float]]]:
    """Work out which parameters to write.

    Returns a list of (parameter, command line value, old table value).
    Without an explicit target the power limits are raised to the burst
    limit the vendor already allows, so the part can hold its boost
    instead of dropping back after a second. That never asks for more
    than the firmware already permits for short bursts.
    """
    plan: List[Tuple[str, int, Optional[float]]] = []

    def current(param: str) -> Optional[float]:
        entry = rows.get(param)
        return entry.get("value") if entry else None

    def supported(param: str) -> bool:
        """The CPU has this metric and reports a real value for it."""
        entry = rows.get(param)
        return entry is not None and entry.get("value") is not None

    if ppt_watts is not None:
        for param in _POWER_PARAMS:
            if supported(param):
                plan.append((param, _cli_value(param, ppt_watts), current(param)))
    else:
        fast = current("fast-limit")
        if fast is not None:
            for param in _POWER_PARAMS:
                if not supported(param):
                    continue
                old = current(param)
                if old is not None and old < fast:
                    plan.append((param, _cli_value(param, fast), old))

    if tdc_amps is not None:
        for param in ("vrm-current", "vrmsoc-current"):
            if param in rows:
                plan.append((param, _cli_value(param, tdc_amps), current(param)))

    if edc_amps is not None:
        for param in ("vrmmax-current", "vrmsocmax-current"):
            if param in rows:
                plan.append((param, _cli_value(param, edc_amps), current(param)))

    if tctl_temp is not None:
        if "tctl-temp" in rows:
            plan.append(("tctl-temp", int(tctl_temp), current("tctl-temp")))

    if gfxclk_mhz is not None:
        plan.append(("max-gfxclk", _cli_only_value("max-gfxclk", gfxclk_mhz), None))

    return plan


def apply(
    ctx: Context,
    ppt_watts: Optional[float] = None,
    tdc_amps: Optional[float] = None,
    edc_amps: Optional[float] = None,
    tctl_temp: Optional[float] = None,
    gfxclk_mhz: Optional[float] = None,
) -> bool:
    """Apply new SMU limits and verify them."""
    binary = find_ryzenadj(ctx)
    if not binary:
        ctx.unsupported(
            "smu: ryzenadj is not installed; see the README for how to add it"
        )
        return False

    header, rows, error = read_table(ctx)
    if error:
        ctx.error("smu: {0}".format(error))
        return False

    plan = build_plan(rows, ppt_watts, tdc_amps, edc_amps, tctl_temp, gfxclk_mhz)
    if not plan:
        ctx.ok("smu: the limits are already where they should be")
        return False

    args = [binary]
    for param, value, _old in plan:
        args.append("--{0}={1}".format(param, value))

    if ctx.dry_run:
        ctx.note("would run: {0}".format(" ".join(args)))
        return True

    rc, out, err = ctx.run(args)
    if rc != 0:
        ctx.error("smu: {0}".format((err or out).strip() or "ryzenadj failed"))
        return False

    # Verify: read the table again and compare.
    _header, after, _error = read_table(ctx)
    failed = []
    for param, value, _old in plan:
        if param not in SETTABLE:
            continue
        entry = after.get(param)
        if entry is None or entry.get("value") is None:
            continue
        expected = value / SETTABLE[param][1]
        if abs(entry["value"] - expected) > 0.51:
            failed.append("{0}: wanted {1}, got {2}".format(param, expected, entry["value"]))

    if failed:
        for line in failed:
            ctx.error("smu: {0}".format(line))
        return False

    changed = False
    for param, value, old in plan:
        if old is None:
            continue
        ctx.record(
            {
                "type": "smu",
                "parameter": param,
                "old": old,
                "new": value / SETTABLE[param][1],
            }
        )
        ctx.changed("smu: {0} {1} -> {2}".format(param, old, value / SETTABLE[param][1]))
        changed = True

    if not changed:
        ctx.note("smu: the limits were applied but nothing could be journalled for restore")
    return True
