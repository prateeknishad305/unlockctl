"""Simulated chips.

A lot of what this tool does talks to hardware that no test machine
has: a System Management Network, an SMU mailbox, a CPU topology with
holes in it, a Windows power plan. This module builds those in a
throwaway directory - or, for Windows, in a fake machine - so the logic
can be exercised against a whole range of chips without any of them
being real.

Two sets of chips live here:

* the core audit chips, which cover the shapes a "dead core" takes;
* the gaming chips, which run a whole profile against a machine and
  report the performance difference the unlock makes.

Run it with:

    python3 -m unlockctl.simulate
"""

from __future__ import annotations

import os
import struct
import sys
import tempfile
from typing import Dict, List, Optional, Tuple

from . import cores, perf, profiles, windows
from .context import Context
from .smn import (
    Q3_ARG,
    Q3_CMD,
    Q3_RSP,
    SMN_DATA_OFFSET,
    SMN_INDEX_OFFSET,
    ConfigBus,
)

# SMN address of the core presence mask on the parts that have one.
BC250_MASK_REGISTER = 0x5A870


class FakeConfigBus(ConfigBus):
    """A PCI config space that behaves like the AMD SMN index/data pair.

    Registers live in a dict. Writing the index register picks the
    address; reading or writing the data register touches it. When the
    SMU message register is written, the mailbox answers the way the
    hardware answers it: message 0x98 stores an all ones value in the
    register named by argument 0.
    """

    def __init__(
        self,
        registers: Optional[Dict[int, int]] = None,
        mail_status: int = 0x01,
        apply_message: bool = True,
    ) -> None:
        self.registers: Dict[int, int] = dict(registers or {})
        self.registers.setdefault(Q3_RSP, 0x01)
        self.mail_status = mail_status
        self.apply_message = apply_message
        self.index = 0
        self.writes: List[tuple] = []

    def read(self, offset: int, size: int) -> bytes:
        if offset == SMN_DATA_OFFSET:
            return struct.pack("<I", self.registers.get(self.index, 0))
        return b"\x00" * size

    def write(self, offset: int, data: bytes) -> None:
        if offset == SMN_INDEX_OFFSET:
            self.index = struct.unpack("<I", data)[0]
            return
        if offset != SMN_DATA_OFFSET:
            return
        value = struct.unpack("<I", data)[0]
        self.registers[self.index] = value
        self.writes.append((self.index, value))
        self._answer_the_mailbox()

    def _answer_the_mailbox(self) -> None:
        if self.index != Q3_CMD or not self.apply_message:
            return
        # The SMU only carries the message out when it accepts it. A
        # refusal leaves the target register alone.
        if self.mail_status == 0x01:
            target = self.registers.get(Q3_ARG, 0)
            current = self.registers.get(target, 0)
            self.registers[target] = (current & 0xFFFFFF00) | 0xFF
        self.registers[Q3_RSP] = self.mail_status


# The chips to simulate. Every one of them is a real shape that shows up
# in the wild.
CHIPS: List[Dict[str, object]] = [
    {
        "name": "Ryzen 7 5800X, everything enabled",
        "vendor": "AuthenticAMD",
        "model": "AMD Ryzen 7 5800X",
        "core_ids": list(range(8)),
        "threads_per_core": 2,
        "expect": "complete",
    },
    {
        "name": "Ryzen 3 7330U, SMT switched off in the BIOS",
        "vendor": "AuthenticAMD",
        "model": "AMD Ryzen 3 7330U with Radeon 6 Graphics",
        "core_ids": list(range(4)),
        "threads_per_core": 1,
        "expect": "smt_off",
    },
    {
        "name": "Ryzen 3 7330U, two CPUs taken offline",
        "vendor": "AuthenticAMD",
        "model": "AMD Ryzen 3 7330U with Radeon 6 Graphics",
        "core_ids": list(range(4)),
        "threads_per_core": 2,
        "offline_cpus": [6, 7],
        "expect": "offline_cpus",
        "action": "enable-offline",
    },
    {
        "name": "Ryzen 5 5600X, CPUs taken offline in the middle",
        "vendor": "AuthenticAMD",
        "model": "AMD Ryzen 5 5600X",
        "core_ids": list(range(6)),
        "threads_per_core": 2,
        "offline_cpus": [2, 3],
        "expect": "offline_cpus",
        "action": "enable-offline",
        # An offline CPU is not a missing core. The audit has to tell
        # the two apart, or it sends people looking for a fuse that is
        # perfectly fine.
        "forbid_findings": ["missing_cores"],
    },
    {
        "name": "BC-250 (PS5 APU), one core per CCX hidden",
        "vendor": "AuthenticAMD",
        "model": "AMD BC-250 APU",
        "core_ids": [0, 1, 2, 4, 5, 6],
        "threads_per_core": 2,
        "expect": "missing_cores",
    },
    {
        "name": "BC-250, SMU mask 0x77 released through the SMU",
        "vendor": "AuthenticAMD",
        "model": "AMD BC-250 APU",
        "core_ids": [0, 1, 2, 4, 5, 6],
        "threads_per_core": 2,
        "smu_mask": 0x77,
        "mask_register": BC250_MASK_REGISTER,
        "expect": "missing_cores",
        "action": "unlock-smn",
    },
    {
        "name": "BC-250, mask that does not match the core count",
        "vendor": "AuthenticAMD",
        "model": "AMD BC-250 APU",
        "core_ids": [0, 1, 2, 4, 5, 6],
        "threads_per_core": 2,
        "smu_mask": 0x55,
        "mask_register": BC250_MASK_REGISTER,
        "expect": "missing_cores",
        "action": "unlock-smn-refused",
    },
    {
        "name": "BC-250, mask written anyway with --force",
        "vendor": "AuthenticAMD",
        "model": "AMD BC-250 APU",
        "core_ids": [0, 1, 2, 4, 5, 6],
        "threads_per_core": 2,
        "smu_mask": 0x55,
        "mask_register": BC250_MASK_REGISTER,
        "expect": "missing_cores",
        "action": "unlock-smn-forced",
    },
    {
        "name": "BC-250, the SMU refuses the message",
        "vendor": "AuthenticAMD",
        "model": "AMD BC-250 APU",
        "core_ids": [0, 1, 2, 4, 5, 6],
        "threads_per_core": 2,
        "smu_mask": 0x77,
        "mask_register": BC250_MASK_REGISTER,
        "mail_status": 0xFC,
        "expect": "missing_cores",
        "action": "unlock-smn-refused",
    },
    {
        "name": "a container where the CPU list and the topology disagree",
        "vendor": "AuthenticAMD",
        "model": "AMD Ryzen 3 7330U with Radeon 6 Graphics",
        "core_ids": list(range(4)),
        "threads_per_core": 2,
        "cpuinfo_cores": 2,
        "expect": "unknown",
    },
    {
        "name": "Intel Core i7-13700H, E-cores switched off",
        "vendor": "GenuineIntel",
        "model": "13th Gen Intel(R) Core(TM) i7-13700H",
        "core_ids": list(range(8)),
        "threads_per_core": 2,
        "expect": "complete",
    },
]


# --- the gaming machines ------------------------------------------------
#
# A chip, plus the machine around it: the card, the firmware power
# limits and the tuning knobs the driver ships with.

# The SMU table, in the format RyzenAdj prints it.
SMU_ROWS = [
    ("STAPM LIMIT", "stapm-limit"),
    ("PPT LIMIT FAST", "fast-limit"),
    ("PPT LIMIT SLOW", "slow-limit"),
    ("TDC LIMIT VDD", "vrm-current"),
    ("EDC LIMIT VDD", "vrmmax-current"),
    ("THM LIMIT CORE", "tctl-temp"),
]

CLOCK_OUTPUT = """    Clocks
        Graphics                     : 1725 MHz
        Memory                       : 9501 MHz
        Applications Clocks
            Graphics                 : 300 MHz
            Memory                   : 405 MHz
        Default Applications Clocks
            Graphics                 : 2100 MHz
            Memory                   : 10500 MHz
        Max Clocks
            Graphics                 : 2100 MHz
            Memory                   : 10500 MHz
        Locked Clocks
            Graphics                 : 1200 MHz
            Memory                   : 8000 MHz
"""

GAMING_CHIPS: List[Dict[str, object]] = [
    {
        "name": "Ryzen 7 5800X + RTX 3070, desktop",
        "platform": "linux",
        "vendor": "AuthenticAMD",
        "model": "AMD Ryzen 7 5800X",
        "core_ids": list(range(8)),
        "threads_per_core": 2,
        "offline_cpus": [12, 13],
        "nvidia": {
            "name": "NVIDIA GeForce RTX 3070",
            "power_limit": 150.0,
            "power_default": 220.0,
            "power_max": 220.0,
        },
        "cpu": {"governor": "schedutil", "epp": "balance", "boost": "0"},
        "expect": {
            "threads_gained": 2,
            "cores_gained": 1,
            "gpu_power_gained_watts": 70.0,
            "cpu_perf_unlocked": True,
        },
    },
    {
        "name": "Ryzen 3 7330U + Radeon 610M, thin and light",
        "platform": "linux",
        "vendor": "AuthenticAMD",
        "model": "AMD Ryzen 3 7330U with Radeon 6 Graphics",
        "core_ids": list(range(4)),
        "threads_per_core": 2,
        "amdgpu": {"power_cap": 20.0, "power_cap_max": 26.0},
        "smu": {
            "stapm-limit": 15.0,
            "fast-limit": 30.0,
            "slow-limit": 25.0,
            "vrm-current": 35.0,
            "vrmmax-current": 45.0,
            "tctl-temp": 94.0,
        },
        "cpu": {"governor": "powersave", "epp": "balance", "boost": "0"},
        "expect": {
            "smu_power_gained_watts": 15.0,
            "amdgpu_power_gained_watts": 6.0,
            "cpu_perf_unlocked": True,
        },
    },
    {
        "name": "i7-12700H + RTX 3060, laptop",
        "platform": "linux",
        "vendor": "GenuineIntel",
        "model": "Intel(R) Core(TM) i7-12700H",
        "core_ids": list(range(6)),
        "threads_per_core": 2,
        "nvidia": {
            "name": "NVIDIA GeForce RTX 3060",
            "power_limit": 80.0,
            "power_default": 115.0,
            "power_max": 115.0,
        },
        "rapl": {"pl1": 28.0, "pl2": 28.0, "max": 65.0, "min": 5.0},
        "cpu": {"governor": "powersave", "epp": "balance", "boost": "0", "no_turbo": "1"},
        "expect": {
            "rapl_pl1_gained_watts": 37.0,
            "gpu_power_gained_watts": 35.0,
            "cpu_perf_unlocked": True,
        },
    },
    {
        "name": "Ryzen 7 5800X on Windows 11, cores parked",
        "platform": "windows",
        "vendor": "AuthenticAMD",
        "model": "AMD Ryzen 7 5800X",
        "logical_processors": 16,
        "physical_cores": 8,
        "parked_cores": 2,
        "power_plan": {"PERFEPP": 1, "PERFBOOSTMODE": 1, "PROCTHROTTLEMIN": 5,
                       "PROCTHROTTLEMAX": 100, "CPMINCORES": 4},
        "nvidia": {
            "name": "NVIDIA GeForce RTX 3070",
            "power_limit": 150.0,
            "power_default": 220.0,
            "power_max": 220.0,
        },
        "expect": {
            "threads_gained": 4,
            "cores_gained": 2,
            "cpu_perf_unlocked": True,
            "gpu_power_gained_watts": 70.0,
        },
    },
]


def smu_table(limits: Dict[str, float], family: str = "Raven") -> str:
    """The "ryzenadj --info" output for a set of limits."""
    lines = [
        "CPU Family: {0}".format(family),
        "SMU BIOS Interface Version: 20",
        "Version: v0.18.0",
        "PM Table Version: 400005",
        "| Name | Value | Parameter |",
        "| ------------------- | ---------- | ----------------- |",
    ]
    for name, param in SMU_ROWS:
        lines.append(
            "| {0:<16} | {1:>8.3f} | {2:<17} |".format(name, limits[param], param)
        )
    return "\n".join(lines) + "\n"


class FakeMachine:
    """A whole machine, answering the commands unlockctl runs.

    The fake does not just answer: it remembers. The card's power limit
    really goes up when the tool asks for it, and the SMU table really
    shows the new value afterwards, so the report after an unlock shows
    what the unlock bought.
    """

    def __init__(
        self,
        gpu: Optional[Dict[str, object]] = None,
        smu_limits: Optional[Dict[str, float]] = None,
        power_plan: Optional[Dict[str, int]] = None,
        windows: bool = False,
    ) -> None:
        self.gpu = dict(gpu or {})
        self.smu_limits = dict(smu_limits or {})
        self.power_plan = dict(power_plan or {})
        self.is_windows = windows
        self.calls: List[List[str]] = []

    # -- NVIDIA --------------------------------------------------------
    def _nvidia_value(self, field: str) -> str:
        limit = float(self.gpu.get("power_limit", 0.0))
        default = float(self.gpu.get("power_default", 0.0))
        maximum = float(self.gpu.get("power_max", 0.0))
        values = {
            "index": "0",
            "name": str(self.gpu.get("name", "NVIDIA GeForce RTX 3070")),
            "power.limit": "{0:.2f}".format(limit),
            "power.default_limit": "{0:.2f}".format(default),
            "power.max_limit": "{0:.2f}".format(maximum),
            "enforced.power.limit": "{0:.2f}".format(maximum),
            "clocks.max.sm": "2100.00",
            "persistence_mode": "Disabled",
            "clocks_event_reasons.sw_power_cap": "Active" if limit < maximum else "Not Active",
            "clocks_event_reasons.sw_thermal_slowdown": "Not Active",
            "clocks_event_reasons.hw_slowdown": "Not Active",
            "clocks_event_reasons.applications_clocks_setting": "Not Active",
        }
        return values.get(field, "0.00")

    def _nvidia(self, cmd: List[str]) -> Tuple[int, str, str]:
        if cmd[1:2] == ["--query-gpu=index"]:
            return 0, "0\n", ""
        for arg in cmd[1:]:
            if arg.startswith("--query-gpu="):
                fields = arg.split("=", 1)[1].split(",")
                row = ",".join(self._nvidia_value(field) for field in fields)
                return 0, row + "\n", ""
        if "-q" in cmd:
            return 0, CLOCK_OUTPUT, ""
        if "-pl" in cmd:
            try:
                self.gpu["power_limit"] = float(cmd[cmd.index("-pl") + 1])
            except (IndexError, ValueError):
                return 1, "", "bad value"
            return 0, "", ""
        if "-pm" in cmd:
            self.gpu["persistence_mode"] = "Enabled"
            return 0, "", ""
        return 0, "", ""

    # -- RyzenAdj ------------------------------------------------------
    def _ryzenadj(self, cmd: List[str]) -> Tuple[int, str, str]:
        if "--info" in cmd:
            if not self.smu_limits:
                return 1, "", "no SMU"
            return 0, smu_table(self.smu_limits), ""
        for arg in cmd[1:]:
            if not arg.startswith("--"):
                continue
            name, _, value = arg[2:].partition("=")
            if not name or not value:
                continue
            if name in self.smu_limits:
                self.smu_limits[name] = float(value) / 1000.0
        return 0, "", ""

    # -- powercfg ------------------------------------------------------
    def _powercfg(self, cmd: List[str]) -> Tuple[int, str, str]:
        action = cmd[1] if len(cmd) > 1 else ""
        if action == "/list":
            return (
                0,
                "Power Scheme GUID: 381b4222-f694-41f0-9685-ff5bb260df2e  (Balanced)\n"
                "Power Scheme GUID: 8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c  (High performance)\n",
                "",
            )
        if action == "/getactivescheme":
            return (
                0,
                "Power Scheme GUID: 8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c"
                "  (High performance)\n",
                "",
            )
        if action == "/query":
            alias = cmd[-1]
            value = int(self.power_plan.get(alias, 0))
            guid = windows.SETTINGS.get(alias, {}).get("guid", "")
            return (
                0,
                "Querying the current state of the processor power settings...\n\n"
                "    GUID Alias                            Current AC Power Setting Index\n"
                "    ---------------------------------------\n"
                "    {0:<36}  {1:<10}  0x{2:08X}\n".format(guid, alias, value),
                "",
            )
        if action == "/setacvalueindex":
            alias = cmd[-2]
            try:
                self.power_plan[alias] = int(cmd[-1])
            except ValueError:
                return 1, "", "bad value"
            return 0, "", ""
        if action == "/setactive":
            return 0, "", ""
        return 0, "", ""

    def __call__(self, cmd) -> Tuple[int, str, str]:
        cmd = list(cmd)
        self.calls.append(cmd)
        name = os.path.basename(cmd[0]).lower()
        if name.startswith("nvidia-smi"):
            return self._nvidia(cmd)
        if name.startswith("ryzenadj"):
            return self._ryzenadj(cmd)
        if name == "powercfg":
            return self._powercfg(cmd)
        if cmd[:2] == ["test", "-x"]:
            return (0, "", "") if self.smu_limits else (1, "", "")
        if cmd[0] == "which":
            return (0, "/usr/local/bin/ryzenadj", "") if self.smu_limits else (1, "", "")
        if cmd[0] == "where":
            return (0, "C:\\ryzenadj\\ryzenadj.exe", "") if self.smu_limits else (1, "", "")
        return 0, "", ""


def build_root(root: str, chip: Dict[str, object]) -> str:
    """Create a fake /sys and /proc for one simulated chip."""
    core_ids = list(chip.get("core_ids") or [])  # type: ignore[arg-type]
    threads = int(chip.get("threads_per_core") or 2)
    offline = set(chip.get("offline_cpus") or [])  # type: ignore[arg-type]

    cpus: List[Dict[str, object]] = []
    for core in core_ids:
        for thread in range(threads):
            cpus.append({"id": core * threads + thread, "core": core, "thread": thread})

    files: Dict[str, str] = {}
    for cpu in cpus:
        base = "{0}/cpu{1}".format(cores.CPU_ROOT, cpu["id"])
        files[base + "/topology/core_id"] = "{0}\n".format(cpu["core"])
        files[base + "/topology/physical_package_id"] = "0\n"
        siblings = [
            c["id"] for c in cpus if c["core"] == cpu["core"]
        ]
        files[base + "/topology/thread_siblings_list"] = "{0}\n".format(
            ",".join(str(s) for s in siblings)
        )
        files[base + "/online"] = "0\n" if cpu["id"] in offline else "1\n"

    files["{0}/smt/active".format(cores.CPU_ROOT)] = "{0}\n".format(
        "on" if threads > 1 else "off"
    )

    # The kernel lists every CPU it knows about, offline ones included.
    blocks: List[str] = []
    for cpu in cpus:
        blocks.append(
            "processor\t: {0}\n"
            "vendor_id\t: {1}\n"
            "cpu family\t: 25\n"
            "model\t\t: 113\n"
            "model name\t: {2}\n"
            "stepping\t: 0\n"
            "cpu MHz\t\t: 2200.000\n"
            "cache size\t: 8192 KB\n"
            "physical id\t: 0\n"
            "siblings\t: {3}\n"
            "core id\t\t: {4}\n"
            "cpu cores\t: {5}\n"
            "apicid\t\t: {6}\n".format(
                cpu["id"],
                chip.get("vendor"),
                chip.get("model"),
                len(cpus),
                cpu["core"],
                chip.get("cpuinfo_cores", len(core_ids)),
                cpu["id"],
            )
        )
    files["/proc/cpuinfo"] = "\n".join(blocks)

    for path, content in files.items():
        full = path.lstrip("/") if root == "/" else root + "/" + path.lstrip("/")
        os.makedirs(full.rsplit("/", 1)[0], exist_ok=True)
        with open(full, "w") as fh:
            fh.write(content)
    return root


def build_gaming_root(root: str, chip: Dict[str, object]) -> str:
    """A fake machine: the chip, plus the caps around it."""
    build_root(root, chip)

    cpu = chip.get("cpu") or {}
    vendor = str(chip.get("vendor") or "")
    is_intel = "intel" in vendor.lower()

    files: Dict[str, str] = {
        "{0}/cpu0/cpufreq/scaling_governor".format(cores.CPU_ROOT): "{0}\n".format(
            cpu.get("governor", "schedutil")
        ),
        "{0}/cpu0/cpufreq/scaling_available_governors".format(cores.CPU_ROOT): (
            "performance schedutil powersave\n"
        ),
        "{0}/cpu0/cpufreq/energy_performance_preference".format(cores.CPU_ROOT): (
            "{0}\n".format(cpu.get("epp", "balance"))
        ),
        "{0}/cpu0/cpufreq/energy_performance_available_preferences".format(
            cores.CPU_ROOT
        ): "performance balance\n",
        "{0}/cpufreq/boost".format(cores.CPU_ROOT): "{0}\n".format(
            cpu.get("boost", "0")
        ),
    }
    if is_intel:
        files["{0}/intel_pstate/no_turbo".format(cores.CPU_ROOT)] = "{0}\n".format(
            cpu.get("no_turbo", "1")
        )

    rapl = chip.get("rapl") or {}
    if rapl:
        zone = "/sys/class/powercap/intel-rapl:0"
        files[zone + "/name"] = "package\n"
        files[zone + "/constraint_0_name"] = "long_term\n"
        files[zone + "/constraint_1_name"] = "short_term\n"
        for index, key in ((0, "pl1"), (1, "pl2")):
            files["{0}/constraint_{1}_power_limit_uw".format(zone, index)] = "{0}\n".format(
                int(float(rapl.get(key, 28.0)) * 1e6)
            )
            files["{0}/constraint_{1}_max_power_uw".format(zone, index)] = "{0}\n".format(
                int(float(rapl.get("max", 65.0)) * 1e6)
            )
            files["{0}/constraint_{1}_min_power_uw".format(zone, index)] = "{0}\n".format(
                int(float(rapl.get("min", 5.0)) * 1e6)
            )

    amdgpu = chip.get("amdgpu") or {}
    if amdgpu:
        device = "/sys/class/drm/card0/device"
        files[device + "/power_dpm_force_performance_level"] = "auto\n"
        files[device + "/pp_od_clk_voltage"] = (
            "OD_SCLK: 300 2100\n"
            "OD_MCLK: 625 10000\n"
            "OD_RANGE: SCLK: 300 2400 MCLK: 625 11000 VODDC: 700 1200\n"
        )
        files[device + "/hwmon/hwmon2/name"] = "amdgpu\n"
        files[device + "/hwmon/hwmon2/power1_cap"] = "{0}\n".format(
            int(float(amdgpu.get("power_cap", 20.0)) * 1e6)
        )
        files[device + "/hwmon/hwmon2/power1_cap_max"] = "{0}\n".format(
            int(float(amdgpu.get("power_cap_max", 26.0)) * 1e6)
        )

    for path, content in files.items():
        full = path.lstrip("/") if root == "/" else root + "/" + path.lstrip("/")
        os.makedirs(full.rsplit("/", 1)[0], exist_ok=True)
        with open(full, "w") as fh:
            fh.write(content)
    return root


def run_scenario(chip: Dict[str, object], root: str) -> Dict[str, object]:
    """Audit one simulated chip and run the action it asks for."""
    build_root(root, chip)
    ctx = Context(root=root, allow_smn_write=True)

    topology = cores.read_topology(ctx)
    report = cores.audit(topology)

    result: Dict[str, object] = {
        "name": chip.get("name"),
        "verdict": report.get("verdict"),
        "expected": chip.get("expect"),
        "detail": report.get("summary"),
        "notes": [],
        "ok": report.get("verdict") == chip.get("expect"),
    }

    kinds = [finding.get("kind") for finding in report.get("findings") or []]
    for wanted in chip.get("expect_findings") or []:
        if wanted not in kinds:
            result["ok"] = False
            result["notes"].append("expected a {0} finding".format(wanted))
    for unwanted in chip.get("forbid_findings") or []:
        if unwanted in kinds:
            result["ok"] = False
            result["notes"].append("a {0} finding should not be there".format(unwanted))

    action = chip.get("action")
    if action == "enable-offline":
        cores.enable_offline(ctx)
        after = cores.read_topology(ctx)
        remaining = list(after.get("offline_cpus") or [])
        result["notes"].append(
            "offline CPUs left: {0}".format(remaining or "none")
        )
        result["ok"] = bool(result["ok"]) and not remaining
    elif action and str(action).startswith("unlock-smn"):
        register = int(chip.get("mask_register") or BC250_MASK_REGISTER)  # type: ignore[arg-type]
        bus = FakeConfigBus(
            registers={register: int(chip.get("smu_mask") or 0)},  # type: ignore[arg-type]
            mail_status=int(chip.get("mail_status") or 0x01),  # type: ignore[arg-type]
        )
        before = bus.registers.get(register, 0)
        changed = cores.unlock_cores_via_smn(
            ctx, register, force=action == "unlock-smn-forced", bus=bus
        )
        after = bus.registers.get(register, 0)
        result["notes"].append(
            "mask 0x{0:02X} -> 0x{1:02X} ({2})".format(
                before & 0xFF,
                after & 0xFF,
                "written" if changed else "left alone",
            )
        )
        if action in ("unlock-smn", "unlock-smn-forced"):
            result["ok"] = bool(result["ok"]) and changed and (after & 0xFF) == 0xFF
        else:
            result["ok"] = bool(result["ok"]) and not changed and (after & 0xFF) == before
    return result


def _windows_probe(machine: FakeMachine, chip: Dict[str, object]):
    """A probe that hands over a Windows CPU topology.

    The parked cores are parked because the power plan allows the
    operating system to park them. Switch the parking off and they
    come back, which is what the simulation shows.
    """
    logical = int(chip.get("logical_processors") or 0)
    physical = int(chip.get("physical_cores") or 0)
    parked_cores = int(chip.get("parked_cores") or 0)

    def probe() -> Dict[str, object]:
        parking_allowed = int(machine.power_plan.get("CPMINCORES", 0)) > 0
        sets: List[Dict[str, object]] = []
        parked: List[int] = []
        threads = max(1, logical // max(1, physical))
        for index in range(logical):
            core = index // threads
            is_parked = parking_allowed and core >= physical - parked_cores
            sets.append(
                {
                    "id": index,
                    "group": 0,
                    "logical": index,
                    "core": core,
                    "parked": is_parked,
                }
            )
            if is_parked:
                parked.append(index)
        return {
            "logical_processors": logical,
            "physical_cores": physical,
            "cpu_sets": sets,
            "parked": parked,
        }

    return probe


def run_gaming_scenario(chip: Dict[str, object], root: str) -> Dict[str, object]:
    """Run a whole profile against a fake machine and measure the gain."""
    is_windows = chip.get("platform") == "windows"
    machine = FakeMachine(
        gpu=chip.get("nvidia") or {},
        smu_limits=chip.get("smu") or {},
        power_plan=chip.get("power_plan") or {},
        windows=is_windows,
    )

    if is_windows:
        ctx = Context(
            root=root, runner=machine, platform_name="windows", probe=_windows_probe(machine, chip)
        )
    else:
        build_gaming_root(root, chip)
        ctx = Context(root=root, runner=machine)

    before = perf.envelope(ctx)

    profile_name = "gaming"
    for name, step in profiles.steps_for(profile_name, ctx.platform.name):
        try:
            step(ctx)
        except Exception as exc:  # one broken step must not stop the others
            ctx.error("{0}: {1}".format(name, exc))

    after = perf.envelope(ctx)
    diff = perf.difference(before, after)

    result: Dict[str, object] = {
        "name": chip.get("name"),
        "before": before,
        "after": after,
        "difference": diff,
        "notes": [],
        "ok": True,
    }

    for key, wanted in (chip.get("expect") or {}).items():
        got = diff.get(key)
        if isinstance(wanted, float):
            good = got is not None and abs(float(got) - wanted) < 0.01
        elif isinstance(wanted, bool):
            good = bool(got) == wanted
        else:
            good = got == wanted
        if not good:
            result["ok"] = False
            result["notes"].append(
                "{0}: wanted {1}, got {2}".format(key, wanted, got)
            )

    return result


def run_all() -> List[Dict[str, object]]:
    """Run every simulated chip through the audit."""
    results: List[Dict[str, object]] = []
    for chip in CHIPS:
        with tempfile.TemporaryDirectory() as tmp:
            results.append(run_scenario(chip, tmp))
    return results


def run_gaming_all() -> List[Dict[str, object]]:
    """Run the gaming profile against every simulated machine."""
    results: List[Dict[str, object]] = []
    for chip in GAMING_CHIPS:
        with tempfile.TemporaryDirectory() as tmp:
            results.append(run_gaming_scenario(chip, tmp))
    return results


def _print_results(results: List[Dict[str, object]], columns: List[str]) -> None:
    """Print a table of results."""
    width = max(len(str(r.get("name"))) for r in results) + 2
    header = "{0:<{1}}".format("chip", width)
    for column in columns:
        header += " {0:<14}".format(column)
    header += " result"
    print(header)
    print("-" * len(header))
    failures = 0
    for result in results:
        ok = bool(result.get("ok"))
        if not ok:
            failures += 1
        row = "{0:<{1}}".format(str(result.get("name"))[: width - 2], width)
        for column in columns:
            row += " {0:<14}".format(str(result.get(column, "")))
        row += " {0}".format("PASS" if ok else "FAIL")
        print(row)
        for note in result.get("notes") or []:
            print("{0}    {1}".format(" " * width, note))
    return failures


def main(argv: Optional[List[str]] = None) -> int:
    results = run_all()
    failures = _print_results(
        results, ["verdict", "expected"]
    )

    print("")
    print("{0} of {1} simulated chips behaved as expected".format(
        len(results) - failures, len(results)
    ))

    print("")
    print("gaming machines")
    gaming = run_gaming_all()
    gaming_failures = 0
    for result in gaming:
        diff = result.get("difference") or {}
        cores_before = (result.get("before") or {}).get("cores") or {}
        cores_after = (result.get("after") or {}).get("cores") or {}
        ok = bool(result.get("ok"))
        if not ok:
            gaming_failures += 1
        print(
            "{0:<44} threads {1:<10} cores {2:<10} gpu {3:<10} {4}".format(
                str(result.get("name"))[:44],
                "{0} -> {1}".format(cores_before.get("threads"), cores_after.get("threads")),
                "{0} -> {1}".format(cores_before.get("visible"), cores_after.get("visible")),
                _gpu_delta(result),
                "PASS" if ok else "FAIL",
            )
        )
        for note in result.get("notes") or []:
            print("    {0}".format(note))

    print("")
    print(
        "{0} of {1} gaming machines behaved as expected".format(
            len(gaming) - gaming_failures, len(gaming)
        )
    )
    return 0 if failures == 0 and gaming_failures == 0 else 1


def _gpu_delta(result: Dict[str, object]) -> str:
    """The GPU power difference of one gaming run, for the table."""
    diff = result.get("difference") or {}
    gained = diff.get("gpu_power_gained_watts")
    if gained is None:
        return "-"
    return "{0:+.0f} W".format(gained)


if __name__ == "__main__":
    sys.exit(main())
