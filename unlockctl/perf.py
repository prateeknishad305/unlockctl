"""The performance difference an unlock makes.

Two machines that run the same game do not play the same game: the one
with the caps lifted does more work per second. This module measures
the envelope the machine is allowed to work in - the cores it may use,
the power it may draw, the clocks it may reach - before and after an
unlock, and reports the difference between the two.

The numbers are the ones the driver and the firmware actually expose,
not a benchmark: how many cores are usable, how much power the card
may still draw, how far the long term power limit sits below the burst
limit. A benchmark on top of that measures the machine, this measures
the caps.
"""

from __future__ import annotations

from typing import Dict, List, Optional

from . import cores, status
from .context import Context


def _gpu_headroom(gpu: Dict[str, object]) -> Optional[float]:
    """How many watts the card may still draw."""
    limit = gpu.get("power_limit_watts")
    maximum = gpu.get("power_max_watts")
    if limit is None or maximum is None:
        return None
    return max(0.0, float(maximum) - float(limit))


def envelope(ctx: Context) -> Dict[str, object]:
    """The performance envelope of this machine right now."""
    topology = cores.read_topology(ctx)
    report = status.collect(ctx)
    cpu = report.get("cpu") or {}

    gpus: List[Dict[str, object]] = []
    for gpu in report.get("nvidia") or []:
        gpus.append(
            {
                "index": gpu.get("index"),
                "name": gpu.get("name"),
                "power_limit_watts": gpu.get("power_limit_watts"),
                "power_max_watts": gpu.get("power_max_watts"),
                "headroom_watts": _gpu_headroom(gpu),
            }
        )

    amdgpu: List[Dict[str, object]] = []
    for gpu in report.get("amdgpu") or []:
        cap = gpu.get("power_cap_watts")
        maximum = gpu.get("power_cap_max_watts")
        headroom = None
        if cap is not None and maximum is not None:
            headroom = max(0.0, float(maximum) - float(cap))
        amdgpu.append(
            {
                "device": gpu.get("device"),
                "power_cap_watts": cap,
                "power_cap_max_watts": maximum,
                "headroom_watts": headroom,
            }
        )

    rapl: Dict[str, object] = {"pl1_watts": None, "pl2_watts": None, "max_watts": None}
    zones = cpu.get("rapl") or []
    if zones:
        for key, index in (("pl1_watts", "pl1"), ("pl2_watts", "pl2")):
            values = [
                float(zone[index]["watts"])
                for zone in zones
                if zone.get(index) and zone[index].get("watts") is not None
            ]
            if values:
                rapl[key] = sum(values)
        maxima = [
            float(zone[index]["max_watts"])
            for zone in zones
            if zone.get(index) and zone[index].get("max_watts") is not None
        ]
        if maxima:
            rapl["max_watts"] = max(maxima)

    limits = (cpu.get("smu") or {}).get("limits") or {}
    long_term = limits.get("stapm-limit")
    burst = limits.get("fast-limit")
    smu_headroom = None
    if long_term is not None and burst is not None:
        smu_headroom = max(0.0, float(burst) - float(long_term))

    freq = cpu.get("cpufreq") or {}
    plan = cpu.get("power_plan") or {}
    if freq:
        perf: Dict[str, object] = {
            "governor": ",".join(freq.get("governors") or []),
            "epp": ",".join(freq.get("epps") or []),
            "boost": freq.get("boost"),
        }
    else:
        settings = plan.get("settings") or {}
        perf = {
            "epp": settings.get("PERFEPP"),
            "boost_mode": settings.get("PERFBOOSTMODE"),
            "throttle_min": settings.get("PROCTHROTTLEMIN"),
            "min_unparked_cores": settings.get("CPMINCORES"),
        }

    return {
        "platform": str(ctx.platform),
        "cores": {
            "visible": int(topology.get("cores_visible") or 0),
            "enumerated": int(topology.get("cores_enumerated") or 0),
            "threads": int(topology.get("threads_visible") or 0),
            "threads_per_core": int(topology.get("threads_per_core") or 0),
        },
        "offline_cpus": len(topology.get("offline_cpus") or []),
        "parked_cores": int(topology.get("parked_cores") or 0),
        "cpu_perf": perf,
        "gpu": gpus,
        "amdgpu": amdgpu,
        "rapl": rapl,
        "smu": {
            "long_term_watts": long_term,
            "burst_watts": burst,
            "headroom_watts": smu_headroom,
        },
    }


def _unlocked(perf: Dict[str, object]) -> bool:
    """Is the CPU in its performance state?"""
    if "governor" in perf:
        return (
            perf.get("governor") == "performance"
            and str(perf.get("boost")) == "1"
        )
    return (
        perf.get("epp") == 0
        and perf.get("boost_mode") == 2
        and perf.get("throttle_min") == 100
    )


def _sum_gpu(items: List[Dict[str, object]], key: str) -> Optional[float]:
    """One number out of the per GPU list, added up."""
    values = [item.get(key) for item in items]
    if not values or any(value is None for value in values):
        return None
    return float(sum(float(value) for value in values))  # type: ignore[arg-type]


def difference(before: Dict[str, object], after: Dict[str, object]) -> Dict[str, object]:
    """What changed between two envelopes."""
    cores_before = before.get("cores") or {}
    cores_after = after.get("cores") or {}

    threads_before = int(cores_before.get("threads") or 0)
    threads_after = int(cores_after.get("threads") or 0)
    threads_gained = threads_after - threads_before
    uplift = 0.0
    if threads_before:
        uplift = 100.0 * threads_gained / threads_before

    gpu_before = before.get("gpu") or []
    gpu_after = after.get("gpu") or []
    gpu_gain = None
    limit_before = _sum_gpu(gpu_before, "power_limit_watts")
    limit_after = _sum_gpu(gpu_after, "power_limit_watts")
    if limit_before is not None and limit_after is not None:
        gpu_gain = limit_after - limit_before

    amdgpu_before = before.get("amdgpu") or []
    amdgpu_after = after.get("amdgpu") or []
    amdgpu_gain = None
    cap_before = _sum_gpu(amdgpu_before, "power_cap_watts")
    cap_after = _sum_gpu(amdgpu_after, "power_cap_watts")
    if cap_before is not None and cap_after is not None:
        amdgpu_gain = cap_after - cap_before

    rapl_before = before.get("rapl") or {}
    rapl_after = after.get("rapl") or {}
    rapl_delta: Dict[str, Optional[float]] = {}
    for key in ("pl1_watts", "pl2_watts"):
        old_value = rapl_before.get(key)
        new_value = rapl_after.get(key)
        rapl_delta[key] = (
            None
            if old_value is None or new_value is None
            else float(new_value) - float(old_value)
        )

    smu_before = before.get("smu") or {}
    smu_after = after.get("smu") or {}
    smu_delta = None
    long_before = smu_before.get("long_term_watts")
    long_after = smu_after.get("long_term_watts")
    if long_before is not None and long_after is not None:
        smu_delta = float(long_after) - float(long_before)

    return {
        "cores_gained": int(cores_after.get("visible") or 0)
        - int(cores_before.get("visible") or 0),
        "threads_gained": threads_gained,
        "thread_uplift_pct": uplift,
        "offline_cpus_recovered": int(before.get("offline_cpus") or 0)
        - int(after.get("offline_cpus") or 0),
        "parked_cores_released": int(before.get("parked_cpus") or before.get("parked_cores") or 0)
        - int(after.get("parked_cores") or 0),
        "cpu_perf_before": before.get("cpu_perf"),
        "cpu_perf_after": after.get("cpu_perf"),
        "cpu_perf_unlocked": _unlocked(before.get("cpu_perf") or {})
        != _unlocked(after.get("cpu_perf") or {}),
        "gpu_power_limit_before": limit_before,
        "gpu_power_limit_after": limit_after,
        "gpu_power_gained_watts": gpu_gain,
        "amdgpu_power_gained_watts": amdgpu_gain,
        "rapl_pl1_gained_watts": rapl_delta.get("pl1_watts"),
        "rapl_pl2_gained_watts": rapl_delta.get("pl2_watts"),
        "smu_long_term_before": long_before,
        "smu_long_term_after": long_after,
        "smu_power_gained_watts": smu_delta,
    }


def _fmt(value: Optional[float], unit: str = " W", digits: int = 0) -> str:
    if value is None:
        return "n/a"
    return "{0:.{1}f}{2}".format(value, digits, unit)


def render(before: Dict[str, object], after: Dict[str, object]) -> str:
    """The difference, written out."""
    diff = difference(before, after)
    cores_before = before.get("cores") or {}
    cores_after = after.get("cores") or {}

    lines: List[str] = []
    lines.append("Performance difference")
    lines.append(
        "  cores        : {0} -> {1} ({2:+d})".format(
            cores_before.get("visible"),
            cores_after.get("visible"),
            diff["cores_gained"],
        )
    )
    lines.append(
        "  threads      : {0} -> {1} ({2:+d}, {3:+.1f}%)".format(
            cores_before.get("threads"),
            cores_after.get("threads"),
            diff["threads_gained"],
            diff["thread_uplift_pct"],
        )
    )
    if diff["offline_cpus_recovered"]:
        lines.append(
            "  offline CPUs : {0} brought back online".format(
                diff["offline_cpus_recovered"]
            )
        )
    if diff["parked_cores_released"]:
        lines.append(
            "  parked cores : {0} released".format(diff["parked_cores_released"])
        )
    if diff["cpu_perf_unlocked"]:
        lines.append("  cpu          : {0} -> {1}".format(
            _fmt_cpu_perf(diff["cpu_perf_before"]),
            _fmt_cpu_perf(diff["cpu_perf_after"]),
        ))
    if diff["gpu_power_gained_watts"] is not None:
        lines.append(
            "  gpu power    : {0} -> {1} ({2:+.0f} W)".format(
                _fmt(diff["gpu_power_limit_before"]),
                _fmt(diff["gpu_power_limit_after"]),
                diff["gpu_power_gained_watts"],
            )
        )
    if diff["amdgpu_power_gained_watts"] is not None:
        lines.append(
            "  amdgpu power : {0:+.0f} W of extra power for the card".format(
                diff["amdgpu_power_gained_watts"]
            )
        )
    if diff["rapl_pl1_gained_watts"] is not None:
        lines.append(
            "  intel pl1    : {0:+.0f} W of extra package power".format(
                diff["rapl_pl1_gained_watts"]
            )
        )
    if diff["smu_power_gained_watts"] is not None:
        lines.append(
            "  smu long term: {0} -> {1} ({2:+.1f} W)".format(
                _fmt(diff["smu_long_term_before"], digits=1),
                _fmt(diff["smu_long_term_after"], digits=1),
                diff["smu_power_gained_watts"],
            )
        )
    return "\n".join(lines)


def _fmt_cpu_perf(perf: Optional[Dict[str, object]]) -> str:
    if not perf:
        return "n/a"
    if "governor" in perf:
        return "{0} / boost {1}".format(perf.get("governor") or "?", perf.get("boost") or "?")
    return "epp {0} / boost {1}".format(perf.get("epp"), perf.get("boost_mode"))
