"""NVIDIA GPU caps, driven through nvidia-smi.

What limits a GeForce card's gaming performance:

* The power limit. When the card hits it, the driver drops clocks and
  reports "SW Power Cap" as an active throttle reason. Raising the limit
  to what the driver reports as allowed is the single biggest win.
* Application clocks. If a profile (or a laptop's OEM software) pinned
  the card to lower clocks, the card runs slow even with power to spare.
  "nvidia-smi -rac" puts them back to the default.
* Locked clocks. Same story, reset with "-rgc" / "-rmc".
* Persistence mode, so the card keeps its state instead of re-initialising.

Anything beyond the driver-reported maximum power limit needs a VBIOS
flash. That is deliberately not done here: it can brick a card.
"""

from __future__ import annotations

import csv
import io
import re
from typing import Dict, List, Optional

from .context import Context

SMI = "nvidia-smi"

BASE_FIELDS = [
    "index",
    "name",
    "power.limit",
    "power.default_limit",
    "power.max_limit",
    "clocks.max.sm",
    "persistence_mode",
]

THROTTLE_FIELDS = [
    "clocks_event_reasons.sw_power_cap",
    "clocks_event_reasons.sw_thermal_slowdown",
    "clocks_event_reasons.hw_slowdown",
    "clocks_event_reasons.applications_clocks_setting",
]

# Sections of "nvidia-smi -q -d CLOCK" that carry a Graphics/Memory pair.
CLOCK_SECTIONS = (
    "Applications Clocks",
    "Default Applications Clocks",
    "Locked Clocks",
    "Max Clocks",
)

_VALUE = re.compile(r"^(Graphics|Memory)\s*:\s*(\d+)\s*MHz")


def available(ctx: Context) -> bool:
    rc, _, _ = ctx.run([SMI, "--query-gpu=index", "--format=csv,noheader"])
    return rc == 0


def _query(ctx: Context, fields: List[str]) -> List[dict]:
    """Run a --query-gpu and parse the CSV output into dicts."""
    rc, out, err = ctx.run(
        [SMI, "--query-gpu={0}".format(",".join(fields)), "--format=csv,noheader,nounits"]
    )
    if rc != 0:
        return []
    rows = []
    for row in csv.reader(io.StringIO(out)):
        if len(row) != len(fields):
            continue
        entry = {}
        for name, value in zip(fields, row):
            entry[name] = value.strip()
        rows.append(entry)
    return rows


def _to_float(value: Optional[str]) -> Optional[float]:
    if value is None:
        return None
    try:
        return float(str(value).strip())
    except ValueError:
        return None


def gpu_indices(ctx: Context) -> List[str]:
    rows = _query(ctx, ["index"])
    return [row["index"] for row in rows if row.get("index") is not None]


def query_gpus(ctx: Context) -> List[dict]:
    """Full per-GPU state, with a graceful fallback for older drivers."""
    rows = _query(ctx, list(BASE_FIELDS))
    if not rows:
        return []

    # enforced.power.limit only exists on newer drivers, so it is queried
    # on its own and merged in when it is there.
    enforced = _query(ctx, ["index", "enforced.power.limit"])
    throttle = _query(ctx, ["index"] + THROTTLE_FIELDS)

    out = []
    for row in rows:
        index = row.get("index")
        entry = {
            "index": index,
            "name": row.get("name"),
            "power_limit_watts": _to_float(row.get("power.limit")),
            "power_default_watts": _to_float(row.get("power.default_limit")),
            "power_max_watts": _to_float(row.get("power.max_limit")),
            "enforced_power_limit_watts": None,
            "max_sm_clock_mhz": _to_float(row.get("clocks.max.sm")),
            "persistence_mode": row.get("persistence_mode"),
            "sw_power_cap": False,
            "sw_thermal_slowdown": False,
            "hw_slowdown": False,
            "applications_clocks_setting": False,
        }
        for other in enforced:
            if other.get("index") == index:
                entry["enforced_power_limit_watts"] = _to_float(other.get("enforced.power.limit"))
        for other in throttle:
            if other.get("index") == index:
                entry["sw_power_cap"] = (
                    other.get("clocks_event_reasons.sw_power_cap") or ""
                ).lower() == "active"
                entry["sw_thermal_slowdown"] = (
                    other.get("clocks_event_reasons.sw_thermal_slowdown") or ""
                ).lower() == "active"
                entry["hw_slowdown"] = (
                    other.get("clocks_event_reasons.hw_slowdown") or ""
                ).lower() == "active"
                entry["applications_clocks_setting"] = (
                    other.get("clocks_event_reasons.applications_clocks_setting") or ""
                ).lower() == "active"
        out.append(entry)
    return out


def parse_clock_sections(text: str) -> Dict[str, Dict[str, int]]:
    """Pull the Graphics/Memory pairs out of a CLOCK section dump."""
    sections: Dict[str, Dict[str, int]] = {}
    current = None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped in CLOCK_SECTIONS:
            current = stripped
            sections.setdefault(current, {})
            continue
        match = _VALUE.match(stripped)
        if match and current is not None:
            sections[current][match.group(1)] = int(match.group(2))
    return sections


def clock_state(ctx: Context) -> Dict[str, Dict[str, Dict[str, int]]]:
    """Application clocks and locked clocks, per GPU index.

    Each GPU is queried on its own, because the index is not part of the
    section header in the -q output.
    """
    result: Dict[str, Dict[str, Dict[str, int]]] = {}
    for index in gpu_indices(ctx):
        rc, out, err = ctx.run([SMI, "-i", index, "-q", "-d", "CLOCK"])
        if rc != 0:
            continue
        sections = parse_clock_sections(out)
        if sections:
            result[index] = sections
    return result


def set_power_limit(ctx: Context, index: str, watts: float) -> bool:
    rc, out, err = ctx.run([SMI, "-i", str(index), "-pl", "{0:.0f}".format(watts)])
    if rc != 0:
        ctx.error(
            "gpu{0}: setting the power limit to {1:.0f} W failed: {2}".format(
                index, watts, (err or out).strip()
            )
        )
        return False
    ctx.changed("gpu{0}: power limit set to {1:.0f} W".format(index, watts))
    return True


def unlock(ctx: Context, enable_persistence: bool = True, reset_app_clocks: bool = True) -> bool:
    """Remove the software caps a GeForce card is held to."""
    gpus = query_gpus(ctx)
    if not gpus:
        ctx.unsupported("nvidia-smi: no supported GPU found")
        return False

    touched = False
    clocks = clock_state(ctx)

    for gpu in gpus:
        index = gpu["index"]
        current = gpu["power_limit_watts"]
        maximum = gpu["power_max_watts"]

        if current is not None and maximum is not None and maximum > current + 0.5:
            if ctx.dry_run:
                ctx.note(
                    "would raise gpu{0} power limit {1:.0f} W -> {2:.0f} W".format(
                        index, current, maximum
                    )
                )
                touched = True
            else:
                if set_power_limit(ctx, index, maximum):
                    ctx.record(
                        {
                            "type": "nvidia_power_limit",
                            "index": index,
                            "old": current,
                            "new": maximum,
                        }
                    )
                    touched = True
        elif current is not None and maximum is not None:
            ctx.ok(
                "gpu{0}: the power limit is already at the maximum the driver allows "
                "({1:.0f} W)".format(index, current)
            )

        enforced = gpu.get("enforced_power_limit_watts")
        if enforced is not None and current is not None and enforced < current - 0.5:
            ctx.note(
                "gpu{0}: the card is enforced to {1:.0f} W; going past that needs a VBIOS "
                "flash, which this tool will not do".format(index, enforced)
            )

        state = clocks.get(index, {})
        apps = state.get("Applications Clocks")
        defaults = state.get("Default Applications Clocks")
        if reset_app_clocks and apps and defaults and apps != defaults:
            if ctx.dry_run:
                ctx.note("would reset the application clocks on gpu{0}".format(index))
                touched = True
            else:
                rc, out, err = ctx.run([SMI, "-i", str(index), "-rac"])
                if rc == 0:
                    ctx.changed(
                        "gpu{0}: application clocks reset {1} -> {2}".format(index, apps, defaults)
                    )
                    ctx.record(
                        {
                            "type": "nvidia_command",
                            "index": index,
                            "undo": [
                                SMI,
                                "-i",
                                str(index),
                                "-ac",
                                "{0},{1}".format(
                                    defaults.get("Memory", 0), defaults.get("Graphics", 0)
                                ),
                            ],
                        }
                    )
                    touched = True
                else:
                    ctx.error(
                        "gpu{0}: resetting the application clocks failed: {1}".format(
                            index, (err or out).strip()
                        )
                    )
        elif reset_app_clocks and apps:
            ctx.ok("gpu{0}: the application clocks are already at their defaults".format(index))

        locked = state.get("Locked Clocks")
        if locked:
            for flag, name in (("-rgc", "GPU"), ("-rmc", "memory")):
                rc, out, err = ctx.run([SMI, "-i", str(index), flag])
                if rc == 0:
                    ctx.changed("gpu{0}: the {1} clock lock was removed".format(index, name))
                    touched = True
                else:
                    ctx.error(
                        "gpu{0}: removing the {1} clock lock failed: {2}".format(
                            index, name, (err or out).strip()
                        )
                    )

        if enable_persistence and (gpu.get("persistence_mode") or "").lower() != "enabled":
            if ctx.dry_run:
                ctx.note("would enable persistence mode on gpu{0}".format(index))
                touched = True
            else:
                rc, out, err = ctx.run([SMI, "-i", str(index), "-pm", "1"])
                if rc == 0:
                    ctx.changed("gpu{0}: persistence mode enabled".format(index))
                    ctx.record(
                        {
                            "type": "nvidia_command",
                            "index": index,
                            "undo": [SMI, "-i", str(index), "-pm", "0"],
                        }
                    )
                    touched = True
                else:
                    ctx.error(
                        "gpu{0}: enabling persistence mode failed: {1}".format(
                            index, (err or out).strip()
                        )
                    )

    return touched
