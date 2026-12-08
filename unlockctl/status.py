"""Read-only status report.

Shows what the machine currently limits itself to, so you can see whether
there is anything to unlock in the first place.
"""

from __future__ import annotations

from typing import List

from . import amdgpu, amd, cpufreq, intel, nvidia, util
from .context import Context


def _fmt(value, unit: str = "", digits: int = 1) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return "{0:.{1}f}{2}".format(value, digits, unit)
    return "{0}{1}".format(value, unit)


def collect(ctx: Context) -> dict:
    report = {
        "cpu": {
            "model": util.cpu_model(ctx.root),
            "vendor": util.cpu_vendor(ctx.root),
            "cpufreq": cpufreq.read_state(ctx),
        },
        "nvidia": [],
        "amdgpu": [],
    }

    vendor = (report["cpu"]["vendor"] or "").lower()
    if "genuineintel" in vendor:
        report["cpu"]["rapl"] = intel.read_limits(ctx)
        report["cpu"]["turbo"] = intel.read_turbo(ctx)
    elif "authenticamd" in vendor:
        report["cpu"]["amd"] = amd.read_state(ctx)

    if nvidia.available(ctx):
        report["nvidia"] = nvidia.query_gpus(ctx)
        report["nvidia_clocks"] = nvidia.clock_state(ctx)

    report["amdgpu"] = amdgpu.read_state(ctx)
    return report


def render(report: dict) -> str:
    lines: List[str] = []
    cpu = report.get("cpu") or {}
    lines.append("CPU")
    lines.append("  model      : {0}".format(cpu.get("model") or "unknown"))
    lines.append("  vendor     : {0}".format(cpu.get("vendor") or "unknown"))

    freq = cpu.get("cpufreq") or {}
    lines.append(
        "  governor   : {0}".format(", ".join(freq.get("governors") or []) or "n/a")
    )
    lines.append("  epp        : {0}".format(", ".join(freq.get("epps") or []) or "n/a"))
    lines.append("  boost      : {0}".format(freq.get("boost") or "n/a"))
    if freq.get("no_turbo") is not None:
        lines.append("  no_turbo   : {0}".format(freq.get("no_turbo")))

    for zone in cpu.get("rapl") or []:
        for key, label in (("pl1", "PL1"), ("pl2", "PL2")):
            entry = zone.get(key)
            if not entry:
                continue
            line = "  {0} {1}".format(zone["zone"].split("/")[-1], label)
            line += "      : {0} of {1}".format(
                _fmt(entry.get("watts"), " W", 2), _fmt(entry.get("max_watts"), " W", 2)
            )
            lines.append(line)

    turbo = cpu.get("turbo") or {}
    if turbo and not turbo.get("error"):
        lines.append(
            "  turbo      : max ratio {0}, non-turbo ceiling {1}, table locked: {2}".format(
                turbo.get("max_turbo_ratio"),
                turbo.get("max_non_turbo_ratio"),
                "yes" if turbo.get("turbo_ratio_locked") else "no",
            )
        )
        if turbo.get("turbo_disabled_by_firmware"):
            lines.append("  turbo      : DISABLED by firmware (MSR 0x1A0 bit 38)")

    amd_state = cpu.get("amd") or {}
    if amd_state and not amd_state.get("error"):
        lines.append(
            "  CPB        : {0}".format(
                "disabled by firmware" if amd_state.get("cpb_disabled") else "enabled"
            )
        )
        lines.append("  pstate     : {0}".format(amd_state.get("current_pstate")))

    gpus = report.get("nvidia") or []
    if gpus:
        lines.append("")
        lines.append("NVIDIA GPUs")
        for gpu in gpus:
            lines.append("  gpu{0} {1}".format(gpu["index"], gpu.get("name") or ""))
            lines.append(
                "    power limit   : {0} (default {1}, max {2})".format(
                    _fmt(gpu.get("power_limit_watts"), " W", 0),
                    _fmt(gpu.get("power_default_watts"), " W", 0),
                    _fmt(gpu.get("power_max_watts"), " W", 0),
                )
            )
            if gpu.get("enforced_power_limit_watts"):
                lines.append(
                    "    enforced      : {0}".format(
                        _fmt(gpu.get("enforced_power_limit_watts"), " W", 0)
                    )
                )
            reasons = [
                name
                for name, key in (
                    ("SW power cap", "sw_power_cap"),
                    ("SW thermal slowdown", "sw_thermal_slowdown"),
                    ("HW slowdown", "hw_slowdown"),
                    ("application clocks", "applications_clocks_setting"),
                )
                if gpu.get(key)
            ]
            lines.append(
                "    throttling    : {0}".format(", ".join(reasons) if reasons else "none active")
            )
            lines.append(
                "    persistence   : {0}".format(gpu.get("persistence_mode") or "n/a")
            )

    for gpu in report.get("amdgpu") or []:
        lines.append("")
        lines.append("AMD GPU {0}".format(gpu.get("device")))
        if gpu.get("power_cap_watts") is not None:
            lines.append(
                "    power cap     : {0} of {1}".format(
                    _fmt(gpu.get("power_cap_watts"), " W", 1),
                    _fmt(gpu.get("power_cap_max_watts"), " W", 1),
                )
            )
        lines.append("    perf level    : {0}".format(gpu.get("perf_level") or "n/a"))
        od = gpu.get("od") or {}
        if od:
            lines.append(
                "    overdrive     : {0}".format(
                    ", ".join("{0} {1}-{2} MHz".format(k, v[0], v[1]) for k, v in sorted(od.items()))
                )
            )

    return "\n".join(lines)
