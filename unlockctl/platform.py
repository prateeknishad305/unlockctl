"""Which operating system unlockctl is running on.

Linux and Windows expose the same caps through completely different
doors, so the backends are picked per platform rather than probed at
runtime. The features listed here are the knobs unlockctl knows how to
turn, not the individual implementations.
"""

from __future__ import annotations

import sys
from typing import Dict

LINUX = "linux"
WINDOWS = "windows"
OTHER = "other"

# The value that means "work it out from the running system".
AUTO = "auto"

NAMES = (AUTO, LINUX, WINDOWS)


def detect() -> str:
    """The platform this process is running on."""
    if sys.platform.startswith("win"):
        return WINDOWS
    if sys.platform.startswith("linux"):
        return LINUX
    return OTHER


# What each platform can do.
#
#   msr       raw model specific registers (/dev/cpu/N/msr)
#   smn       the system management network, through the PCI index pair
#   sysfs     /sys, which is where cpufreq and the amdgpu knobs live
#   powercap  the RAPL power limit interface
#   cpufreq   the scaling governor and the energy performance hint
#   powercfg  the Windows power plan
#   nvidia-smi  the NVIDIA driver tool, which ships for both
#   ryzenadj  the SMU client, which ships for both
FEATURES: Dict[str, str] = {
    LINUX: "msr smn sysfs powercap cpufreq nvidia-smi ryzenadj",
    WINDOWS: "powercfg nvidia-smi ryzenadj",
    OTHER: "",
}


class Platform:
    """The platform unlockctl is working on."""

    def __init__(self, name: str = AUTO) -> None:
        if name not in NAMES:
            name = AUTO
        self.name = detect() if name == AUTO else name

    @property
    def is_linux(self) -> bool:
        return self.name == LINUX

    @property
    def is_windows(self) -> bool:
        return self.name == WINDOWS

    def supports(self, feature: str) -> bool:
        """Whether this platform can reach the given kind of knob."""
        return feature in FEATURES.get(self.name, "").split()

    def __str__(self) -> str:
        return self.name

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Platform):
            return self.name == other.name
        if isinstance(other, str):
            return self.name == other
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self.name)
