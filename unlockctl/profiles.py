"""Profiles bundle the individual unlocks into named presets.

"gaming"      - what a player wants: the card is not held at a low power
                limit, the CPU is allowed to boost, no stale clock locks.
"balanced"    - the same idea but the CPU power limits are left alone, so
                the machine stays quiet when it is idle.
"ryzen-mobile"- for the thin and light AMD APUs (7020 / 7030 series and
                friends). The long term SMU limit is raised to the burst
                limit the vendor already allows, which is what stops a
                15 W part from dropping back to base clock mid game.
"max"         - everything, including raw MSR writes, the SMU limits and
                AMD overdrive. This is the one that can actually heat
                things up.
"""

from __future__ import annotations

from typing import Callable, Dict, List, Tuple

from . import amdgpu, amd, cores, cpufreq, intel, nvidia, platform, smu, util, windows
from .context import Context


def _is_amd_cpu(ctx: Context) -> bool:
    vendor = (util.cpu_vendor(ctx.root) or "").lower()
    return "authenticamd" in vendor


def _is_intel_cpu(ctx: Context) -> bool:
    vendor = (util.cpu_vendor(ctx.root) or "").lower()
    return "genuineintel" in vendor


def _cpu_burst(ctx: Context) -> bool:
    """CPU power limits: raise PL1/PL2 to the hardware maximum.

    Intel exposes them through powercap. AMD keeps its limits in the SMU,
    so there is nothing equivalent to raise from userspace.
    """
    if _is_amd_cpu(ctx):
        ctx.skip("amd: the package power limits live in the SMU, nothing to raise here")
        return False
    return intel.apply_power_limits(ctx)


def _cpu_boost_settings(ctx: Context) -> bool:
    touched = cpufreq.set_governor(ctx, "performance")
    touched = cpufreq.set_epp(ctx, "performance") or touched
    touched = cpufreq.set_boost(ctx, True) or touched
    touched = cpufreq.set_no_turbo(ctx, False) or touched
    return touched


def _intel_turbo(ctx: Context) -> bool:
    if not _is_intel_cpu(ctx):
        ctx.skip("intel turbo: this is not an Intel CPU")
        return False
    return intel.unlock_turbo(ctx)


def _amd_cpb(ctx: Context) -> bool:
    if not _is_amd_cpu(ctx):
        ctx.skip("amd cpb: this is not an AMD CPU")
        return False
    return amd.enable_cpb(ctx)


def _amd_pstate(ctx: Context) -> bool:
    if not _is_amd_cpu(ctx):
        ctx.skip("amd pstate: this is not an AMD CPU")
        return False
    return amd.unlock_pstate_limit(ctx)


def _smu_limits(ctx: Context) -> bool:
    """Raise the long term SMU limit to the burst limit the vendor allows."""
    if not _is_amd_cpu(ctx):
        ctx.skip("smu: this is not an AMD CPU")
        return False
    if not smu.find_ryzenadj(ctx):
        ctx.skip("smu: ryzenadj is not installed, skipping the SMU limits")
        return False
    return smu.apply(ctx)


def _nvidia_caps(ctx: Context) -> bool:
    if not nvidia.available(ctx):
        ctx.skip("nvidia: no NVIDIA GPU on this machine")
        return False
    return nvidia.unlock(ctx)


def _amdgpu_caps(ctx: Context) -> bool:
    touched = amdgpu.raise_power_cap(ctx)
    touched = amdgpu.set_perf_level(ctx, "auto") or touched
    return touched


def _amdgpu_overdrive(ctx: Context) -> bool:
    return amdgpu.set_overdrive(ctx)


def _core_recovery(ctx: Context) -> bool:
    """Bring back the cores the kernel or the operating system took away.

    A CPU that was parked or taken offline is a core the machine does
    not use, whatever the power limits say. Every profile that aims at
    performance recovers them.
    """
    result = cores.recover(ctx)
    return bool(result.get("changed"))


def _windows_cpu_power(ctx: Context) -> bool:
    """The Windows answer to the governor, the EPP and the boost switch.

    On Windows all three live in the power plan.
    """
    return windows.unlock_cpu(ctx)


def _windows_core_recovery(ctx: Context) -> bool:
    """Wake the cores the operating system parked."""
    return cores.unpark_cores(ctx)


# What the Windows power plan and the shared backends can do. The MSR
# and SMN paths do not exist on Windows, so they are simply not in
# these lists.
WINDOWS_PROFILES: Dict[str, List[Tuple[str, Callable[[Context], bool]]]] = {
    "gaming": [
        ("cpu-power-plan", _windows_cpu_power),
        ("core-recovery", _windows_core_recovery),
        ("nvidia-caps", _nvidia_caps),
        ("smu-power-limits", _smu_limits),
    ],
    "balanced": [
        ("cpu-power-plan", _windows_cpu_power),
        ("nvidia-caps", _nvidia_caps),
        ("smu-power-limits", _smu_limits),
    ],
    "ryzen-mobile": [
        ("cpu-power-plan", _windows_cpu_power),
        ("core-recovery", _windows_core_recovery),
        ("smu-power-limits", _smu_limits),
        ("nvidia-caps", _nvidia_caps),
    ],
    "max": [
        ("cpu-power-plan", _windows_cpu_power),
        ("core-recovery", _windows_core_recovery),
        ("nvidia-caps", _nvidia_caps),
        ("smu-power-limits", _smu_limits),
    ],
}


PROFILES: Dict[str, Dict[str, object]] = {
    "gaming": {
        "description": "Gaming: full GPU power, unlocked CPU boost, no stale clock locks.",
        "needs_msr": False,
        "steps": [
            ("cpu-governor", _cpu_boost_settings),
            ("core-recovery", _core_recovery),
            ("cpu-power-limits", _cpu_burst),
            ("smu-power-limits", _smu_limits),
            ("nvidia-caps", _nvidia_caps),
            ("amdgpu-caps", _amdgpu_caps),
        ],
    },
    "balanced": {
        "description": "Same GPU work, but the CPU power limits stay as the firmware set them.",
        "needs_msr": False,
        "steps": [
            ("cpu-governor", _cpu_boost_settings),
            ("core-recovery", _core_recovery),
            ("nvidia-caps", _nvidia_caps),
            ("amdgpu-caps", _amdgpu_caps),
        ],
    },
    "ryzen-mobile": {
        "description": (
            "For thin and light AMD APUs: the long term SMU limit goes up to the "
            "burst limit the vendor already allows, so the boost is held instead "
            "of dropping back to base clock."
        ),
        "needs_msr": False,
        "steps": [
            ("cpu-governor", _cpu_boost_settings),
            ("core-recovery", _core_recovery),
            ("amd-cpb", _amd_cpb),
            ("smu-power-limits", _smu_limits),
            ("amdgpu-caps", _amdgpu_caps),
        ],
    },
    "max": {
        "description": "Everything, including raw MSR writes, the SMU limits and AMD overdrive.",
        "needs_msr": True,
        "steps": [
            ("cpu-governor", _cpu_boost_settings),
            ("core-recovery", _core_recovery),
            ("cpu-power-limits", _cpu_burst),
            ("intel-turbo", _intel_turbo),
            ("amd-cpb", _amd_cpb),
            ("amd-pstate-limit", _amd_pstate),
            ("smu-power-limits", _smu_limits),
            ("nvidia-caps", _nvidia_caps),
            ("amdgpu-caps", _amdgpu_caps),
            ("amdgpu-overdrive", _amdgpu_overdrive),
        ],
    },
}


def steps_for(
    profile: str, platform_name: str = platform.LINUX
) -> List[Tuple[str, Callable[[Context], bool]]]:
    """The steps of a profile, for the platform the tool runs on.

    The Linux and the Windows profiles are not the same list. Windows
    has no cpufreq, no powercap and no MSR, so the CPU work happens
    through the power plan instead.
    """
    if platform_name == platform.WINDOWS:
        steps = WINDOWS_PROFILES.get(profile)
        if steps is None:
            raise KeyError(profile)
        return list(steps)

    entry = PROFILES.get(profile)
    if entry is None:
        raise KeyError(profile)
    return list(entry["steps"])  # type: ignore[arg-type]


def needs_msr(profile: str) -> bool:
    entry = PROFILES.get(profile)
    return bool(entry and entry.get("needs_msr"))
