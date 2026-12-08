"""AMD GPU caps, driven through the amdgpu sysfs interface.

The amdgpu driver exposes:

* hwmon power1_cap / power1_cap_max - the board power cap.
* power_dpm_force_performance_level - auto / low / high / manual.
* pp_od_clk_voltage - the overdrive interface. Reading it reports the
  clock range the card is currently allowed to use (OD_SCLK, OD_MCLK,
  OD_CCLK, OD_FCLK) and the range the hardware itself supports
  (OD_RANGE). Writing it is a command interface: each write is one
  command, for example "s 1 2400" to set the maximum engine clock, and
  "c" to commit.

The OD file has different formats per ASIC generation, so the parser reads
what the driver actually reports and only writes a format it recognises.
Overdrive is opt-in: it is the one part of this tool that can overheat a
card, and the driver will happily let you ask for more than the board can
hold.
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

from . import util
from .context import Context

DRM = "/sys/class/drm"

_RANGE = re.compile(r"OD_RANGE:\s*(?P<body>.+)")
_PAIR = re.compile(r"(?P<name>SCLK|MCLK|CCLK|FCLK)\s*:\s*(?P<lo>\d+)\s+(?P<hi>\d+)")
_OD_CURRENT = re.compile(r"OD_(?P<kind>SCLK|MCLK|CCLK|FCLK)\s*:\s*(?P<lo>\d+)\s+(?P<hi>\d+)")
_OD_LEGACY = re.compile(r"OD_(?P<kind>SCLK|MCLK)\s*:\s*\d+\s*:\s*(?P<lo>\d+)\s+(?P<hi>\d+)")

# The command letter the driver uses for each clock domain.
COMMAND_LETTER = {"SCLK": "s", "MCLK": "m", "CCLK": "c", "FCLK": "f"}


def _cards(ctx: Context) -> List[str]:
    out = []
    for name in util.listdir(DRM, ctx.root):
        if not name.startswith("card") or not name[4:].isdigit():
            continue
        device = "{0}/{1}/device".format(DRM, name)
        if util.exists(device, ctx.root):
            out.append(device)
    return out


def _hwmon_dirs(ctx: Context, device: str) -> List[str]:
    base = "{0}/hwmon".format(device)
    out = []
    for name in util.listdir(base, ctx.root):
        path = "{0}/{1}".format(base, name)
        if util.exists(path, ctx.root):
            out.append(path)
    return out


def _od_current(ctx: Context, device: str) -> Dict[str, Tuple[int, int]]:
    """The clock range the card is currently allowed to use."""
    raw = ctx.read_text("{0}/pp_od_clk_voltage".format(device))
    if not raw:
        return {}
    ranges: Dict[str, Tuple[int, int]] = {}
    for match in _OD_CURRENT.finditer(raw):
        ranges[match.group("kind")] = (int(match.group("lo")), int(match.group("hi")))
    for match in _OD_LEGACY.finditer(raw):
        ranges.setdefault(match.group("kind"), (int(match.group("lo")), int(match.group("hi"))))
    return ranges


def _od_ceiling(ctx: Context, device: str) -> Dict[str, Tuple[int, int]]:
    """The range the hardware supports, as reported by OD_RANGE."""
    raw = ctx.read_text("{0}/pp_od_clk_voltage".format(device))
    if not raw:
        return {}
    ceiling: Dict[str, Tuple[int, int]] = {}
    match = _RANGE.search(raw)
    if not match:
        return ceiling
    for pair in _PAIR.finditer(match.group("body")):
        ceiling[pair.group("name")] = (int(pair.group("lo")), int(pair.group("hi")))
    return ceiling


def read_state(ctx: Context) -> List[dict]:
    """Per-AMD-GPU state for reporting."""
    out = []
    for device in _cards(ctx):
        entry = {
            "device": device,
            "perf_level": ctx.read_text("{0}/power_dpm_force_performance_level".format(device)),
            "od": _od_current(ctx, device),
            "od_ceiling": _od_ceiling(ctx, device),
        }
        for hwmon in _hwmon_dirs(ctx, device):
            cap = ctx.read_text("{0}/power1_cap".format(hwmon))
            cap_max = ctx.read_text("{0}/power1_cap_max".format(hwmon))
            if cap is not None:
                entry["power_cap_watts"] = int(cap) / 1e6
                entry["power_cap_max_watts"] = int(cap_max) / 1e6 if cap_max else None
        out.append(entry)
    return out


def _write(ctx: Context, path: str, value: str, label: str) -> bool:
    """Write a single value to a sysfs file."""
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
    ctx.record({"type": "file", "path": path, "old": old, "new": value.strip()})
    ctx.changed("{0}: {1} -> {2}".format(label, path, value))
    return True


def raise_power_cap(ctx: Context) -> bool:
    """Move the board power cap up to the maximum the driver reports."""
    touched = False
    for device in _cards(ctx):
        for hwmon in _hwmon_dirs(ctx, device):
            cap_path = "{0}/power1_cap".format(hwmon)
            max_path = "{0}/power1_cap_max".format(hwmon)
            cap = ctx.read_text(cap_path)
            cap_max = ctx.read_text(max_path)
            if cap is None or cap_max is None:
                continue
            if int(cap) >= int(cap_max):
                ctx.ok("{0}: the power cap is already at the maximum".format(hwmon))
                continue
            touched = _write(ctx, cap_path, cap_max, "amdgpu power cap") or touched
    return touched


def set_perf_level(ctx: Context, level: str = "auto") -> bool:
    touched = False
    for device in _cards(ctx):
        touched = (
            _write(
                ctx,
                "{0}/power_dpm_force_performance_level".format(device),
                level,
                "amdgpu perf level",
            )
            or touched
        )
    return touched


def set_overdrive(ctx: Context) -> bool:
    """Raise the overdrive ceiling to what the hardware reports it supports.

    Only clock ceilings are touched, never the voltage curve.
    """
    touched = False
    for device in _cards(ctx):
        path = "{0}/pp_od_clk_voltage".format(device)
        raw = ctx.read_text(path)
        if not raw:
            ctx.skip("amdgpu: no pp_od_clk_voltage on {0}".format(device))
            continue

        current = _od_current(ctx, device)
        ceiling = _od_ceiling(ctx, device)
        if not current:
            ctx.unsupported(
                "amdgpu: unrecognised pp_od_clk_voltage format on {0}".format(device)
            )
            continue
        if not ceiling:
            ctx.skip("amdgpu: the driver reports no OD_RANGE, leaving the clocks alone")
            continue

        commands = []
        restore = []
        for kind in ("SCLK", "MCLK", "CCLK", "FCLK"):
            if kind not in ceiling or kind not in current:
                continue
            target = ceiling[kind][1]
            if target <= current[kind][1]:
                continue
            commands.append("{0} 1 {1}".format(COMMAND_LETTER[kind], target))
            restore.append("{0} 1 {1}".format(COMMAND_LETTER[kind], current[kind][1]))

        if not commands:
            ctx.ok("amdgpu: the clock ceilings are already at the hardware maximum")
            continue

        if ctx.dry_run:
            ctx.note("would write {0}: {1}".format(path, "; ".join(commands + ["c"])))
            touched = True
            continue

        # The driver wants manual mode before it accepts overdrive writes.
        level_path = "{0}/power_dpm_force_performance_level".format(device)
        old_level = ctx.read_text(level_path)
        if old_level is not None and old_level.strip() != "manual":
            util.write_text_err(level_path, "manual", ctx.root)

        failed = False
        for command in commands + ["c"]:
            ok, err = util.write_text_err(path, command, ctx.root)
            if not ok:
                ctx.error("amdgpu: writing '{0}' failed: {1}".format(command, err))
                failed = True

        if old_level is not None and old_level.strip() != "manual":
            util.write_text_err(level_path, old_level, ctx.root)

        if failed:
            continue

        new_raw = ctx.read_text(path) or ""
        new_current = _od_current(ctx, device)
        if new_current and new_current == current:
            ctx.error("amdgpu: the overdrive write did not change the reported ceilings")
            continue
        if not new_current:
            ctx.note("amdgpu: the driver did not echo the new ceilings back, cannot verify")

        ctx.changed(
            "amdgpu: clock ceilings {0} -> {1}".format(
                {k: v[1] for k, v in current.items()},
                {k: v[1] for k, v in (new_current or current).items()},
            )
        )
        ctx.record(
            {
                "type": "amdgpu_od",
                "path": path,
                "applied": commands + ["c"],
                "restore": restore + ["c"],
            }
        )
        touched = True

    return touched
