# unlockctl

Remove the performance caps that GPU drivers and CPU firmware put on a
machine, and put them back when you are done.

Linux and Windows are both supported. The caps are the same on both
systems - a card held at a low power limit, a core parked by the
operating system, a long term power limit below the burst limit - they
just sit behind different doors. On Linux that is cpufreq, powercap,
the MSRs and the SMU. On Windows it is the power plan, `nvidia-smi` and
`ryzenadj.exe`. [docs/WINDOWS.md](docs/WINDOWS.md) has the details.

`gpu-unlock` does one specific job: it lifts the half-rate FP16/BF16/TF32
cap that NVIDIA puts on GeForce tensor cores, so AI training and inference
run at the speed of a professional card. That is a register-level hack in a
kernel module, and it does not touch the caps that decide how fast a game
actually runs.

`unlockctl` covers the other half:

| Cap | Where it lives | What unlockctl does |
| --- | --- | --- |
| GPU power limit | `nvidia-smi` / amdgpu `power1_cap` | raises it to the maximum the driver allows |
| GPU application clocks | `nvidia-smi -ac` | resets them to the default (`-rac`) |
| GPU locked clocks | `nvidia-smi -lgc` / `-lmc` | removes the lock (`-rgc` / `-rmc`) |
| GPU persistence | `nvidia-smi -pm` | turns it on so the card keeps its state |
| AMD GPU overdrive ceiling | `pp_od_clk_voltage` | raises the clock ceiling to the hardware maximum |
| Intel package power limits | powercap sysfs / MSR 0x610 | raises PL1 and PL2 to the hardware maximum |
| AMD package power limits | SMU (via RyzenAdj, on both platforms) | raises the long term limit to the burst limit |
| CPU turbo disabled by firmware | MSR 0x1A0 bit 38 | clears the bit |
| CPU max non-turbo ratio | MSR 0x1AE | raises it to the turbo table maximum |
| AMD core performance boost | MSR 0xC0010015 bit 25 | clears `CpbDis` |
| AMD P-state limit | MSR 0xC0010061 | allows P0 again |
| Governor / EPP / boost | cpufreq sysfs, or the Windows power plan | sets `performance` and EPP `performance` |
| Offline CPUs | `/sys/devices/system/cpu/cpuN/online` | brings them back online |
| Cores parked by the operating system | the Windows power plan (CPMINCORES) | stops the parking |
| Cores hidden behind an SMU mask | SMN / SMU mailbox | asks the SMU to release them |

Everything is journalled, so `unlockctl restore` puts the machine back the
way it was. Every write is read back and verified; a change that does not
stick is reported as an error, not as a success.

## Install

```sh
git clone https://github.com/you/unlockctl
cd unlockctl
sudo ./install.sh
```

The installer copies the package to `/usr/lib/unlockctl`, puts the
`unlockctl` command in `/usr/local/bin`, and installs a systemd unit
that applies the gaming profile at boot.

To run it straight from the checkout:

```sh
python3 -m unlockctl status
```

## Use

```sh
sudo unlockctl status                 # what is capped right now
sudo unlockctl unlock --profile gaming
sudo unlockctl unlock --profile gaming --dry-run
sudo unlockctl restore                # put everything back
```

On Windows the same commands work, and they reach the power plan
instead of the Linux interfaces:

```sh
python3 -m unlockctl status
python3 -m unlockctl unlock --profile gaming
```

`--platform windows` (or `--platform linux`) forces the platform, which
is what the test suite and the simulator use. See
[docs/WINDOWS.md](docs/WINDOWS.md) for what Windows can and cannot do.

## CPU cores

"Dead core" is four different problems, and only three of them can be
fixed from a running system:

```sh
sudo unlockctl cores status          # which kind of problem is this?
sudo unlockctl cores recover         # try every fix this machine supports
```
* **SMT switched off** - the core is fine, its second thread is hidden.
  Fix it in the BIOS or in the kernel command line.
* **A CPU was taken offline** - `enable-offline` writes the online bit
  back and `unlockctl restore` puts it back.
* **A core parked by the operating system** - Windows parks idle cores
  and only wakes them when it feels like it, so a game that touches
  four cores gets four cores. `cores recover` stops the parking.
* **The core was never enumerated** - the vendor fused it off or the
  part was down-cored. On the rare chip that keeps its cores behind a
  writable SMU mask, `cores unlock-smn` can ask the SMU to release them.

`cores recover` walks the ladder - offline CPUs first, then the parked
cores, then the SMU mask when you name the register - and reports what
came back.

An offline CPU is not a missing core, and the audit now tells the two
apart. Before, a CPU taken out of the middle of a chip could be
reported as a core that was never enumerated, which sends people
looking for a fuse that is perfectly fine.

[docs/CORES.md](docs/CORES.md) has the details, the risks and how to
find the mask address for your own chip. The chip simulator shows what
the tool decides on a whole range of chips:

```sh
python3 -m unlockctl.simulate
```

Profiles:

* **gaming** - full GPU power, unlocked CPU boost, no stale clock
  locks, the cores the kernel or the operating system took away, and
  the long term power limit of the CPU raised to the burst limit the
  firmware already allows.
* **balanced** - the same GPU work, but the CPU power limits stay as the
  firmware set them, so the machine stays quiet when it is idle.
* **ryzen-mobile** - for thin and light AMD APUs such as the Ryzen 5
  7520U. The long term SMU limit is raised to the burst limit the vendor
  already allows, so the boost is held instead of dropping back to base
  clock after a second. See [docs/RYZEN-7020.md](docs/RYZEN-7020.md).
* **max** - everything, including raw MSR writes, the SMU limits and AMD
  overdrive. This is the one that can actually heat things up.

Extra overrides, which work with any profile:

```sh
sudo unlockctl unlock --profile ryzen-mobile --ppt-watts 25
sudo unlockctl unlock --profile ryzen-mobile --tdc-amps 40 --edc-amps 50
sudo unlockctl unlock --profile ryzen-mobile --gfxclk-mhz 1900
```

Raw MSR access is opt-in and needs two things:

```sh
sudo modprobe msr
sudo sysctl -w kernel.msr.allow_writes=on   # kernels 5.9 and newer
sudo unlockctl unlock --profile max --allow-msr-write
```

## What it will not do

* **No VBIOS flashing.** Some cards enforce a power limit below what the
  driver reports as allowed. Going past that needs a VBIOS flash, which
  can permanently brick a card. unlockctl reports the enforced limit and
  stops there.
* **No firmware-locked limits.** When the BIOS locks the RAPL registers,
  the kernel refuses the write. unlockctl says "locked by firmware" and
  leaves it alone, because only a BIOS/UEFI change frees it.
* **No voltage changes.** Overdrive only touches clock ceilings, never the
  voltage curve.
* **No new silicon.** A Ryzen 5 7520U has two Radeon 610M compute units
  and a Ryzen 3 7330U has six Vega ones. unlockctl removes the caps that
  hold the 7520U back; it cannot add compute units to it.
* **No firmware patching.** A core that the vendor fused off cannot be
  brought back by software, and the only route that could is patching
  AGESA and reflashing the SPI chip. unlockctl does not flash anything.
  The one exception is the rare chip that gates its cores behind a
  writable SMU mask, and that path needs an explicit flag, an explicit
  register address and a read back check.
* **No MSR or SMN writes on Windows.** Windows has no `/dev/cpu/N/msr`
  and no System Management Network, so the raw register paths - the
  RAPL limits, the turbo ratios, HWCR, the SMU core mask - are reported
  as unavailable there rather than silently skipped. The power plan,
  `nvidia-smi` and `ryzenadj.exe` still work.

## Safety

Raising a power limit means the CPU or GPU can draw more power for longer.
That is fine on a desktop with a decent cooler, and not fine on a laptop
whose cooling cannot keep up. `unlockctl status` prints what the machine
is currently limited to, so you can see the gap before you close it.

The SMU limits are only ever raised to what the firmware already allows
for short bursts, unless you ask for a specific value with `--ppt-watts`.

Every change is reversible with `unlockctl restore`. The journal lives in
`/var/lib/unlockctl/state.json`.

## Layout

```
unlockctl/
├── unlockctl/
│   ├── cli.py         command line interface
│   ├── status.py      the read-only report
│   ├── profiles.py    named presets
│   ├── nvidia.py      NVIDIA caps, through nvidia-smi
│   ├── amdgpu.py      AMD GPU caps, through sysfs
│   ├── intel.py       Intel CPU caps
│   ├── amd.py         AMD CPU caps
│   ├── smu.py         AMD SMU power limits, through RyzenAdj
│   ├── cores.py       CPU core audit and core restoration
│   ├── smn.py         SMN register access and the SMU mailbox
│   ├── platform.py    which platform this is, and what it can do
│   ├── windows.py     the Windows power plan and the parked cores
│   ├── perf.py        the performance difference an unlock makes
│   ├── simulate.py    simulated chips and simulated gaming machines
│   ├── cpufreq.py     governor, EPP, boost
│   ├── msr.py         MSR access and bit layouts
│   ├── restore.py     undo
│   └── state.py       the journal
├── tests/             unit tests, no hardware needed
├── docs/              the guides
├── systemd/           the boot unit
└── install.sh
```

## Tests

The test suite runs against fake sysfs trees, a fake `nvidia-smi`, a
fake `ryzenadj` and a fake `powercfg`, so it needs no special hardware:

```sh
python3 -m unittest discover -s tests -t .
python3 -m unlockctl.simulate      # the core logic against simulated chips
```

The simulator runs a whole range of chips through the core audit, and a
whole range of machines through the gaming profile, and reports the
performance difference the unlock makes:

```
gaming machines
Ryzen 7 5800X + RTX 3070, desktop            threads 14 -> 16   cores 7 -> 8     gpu +70 W      PASS
Ryzen 3 7330U + Radeon 610M, thin and light  threads 8 -> 8     cores 4 -> 4     gpu +0 W       PASS
i7-12700H + RTX 3060, laptop                 threads 12 -> 12   cores 6 -> 6     gpu +35 W      PASS
Ryzen 7 5800X on Windows 11, cores parked    threads 12 -> 16   cores 6 -> 8     gpu +70 W      PASS
```

## Sources

* Intel RAPL bit layout: `drivers/powercap/intel_rapl_msr.c` in the Linux
  kernel.
* Powercap sysfs interface:
  <https://docs.kernel.org/power/powercap/powercap.html>
* Intel RAPL domain names (`long_term`, `short_term`):
  `drivers/powercap/intel_rapl_common.c`.
* AMD `HWCR[CpbDis]` (MSR 0xC0010015 bit 25): AMD Family 17h
  Programmers Reference, and the `amdctl` project.
* AMD `MSRC001_0061` P-state current limit: AMD Family 17h OSRR.
* `intel_pstate` and `amd-pstate` sysfs attributes:
  <https://docs.kernel.org/admin-guide/pm/intel_pstate.html> and
  <https://docs.kernel.org/admin-guide/pm/amd-pstate.html>
* amdgpu overdrive interface:
  <https://docs.kernel.org/gpu/amdgpu/thermal.html>
* `nvidia-smi` options and throttle reasons: the `nvidia-smi` man page.
* SMU power metric table and the RyzenAdj command line:
  <https://github.com/FlyGoat/RyzenAdj> and its options wiki.
* The `ryzen_smu` kernel module: <https://github.com/amkillam/ryzen_smu>.
* SMN access over the PCI index/data pair and the SMU mailbox: the AMD
  Family 17h Programmers Reference.
* The SMU core presence mask and message 0x98:
  <https://github.com/rw-r-r-0644/bc250-core-unlock> and
  <https://github.com/GabriWar/bc250-core-cu-unlock>.
* Why a fused core cannot come back, from a BIOS dump analysis:
  <https://github.com/DeDuplicate/AMD-BC-250_CPU-REASEARCH>.
* The Windows processor power plan and the settings unlockctl changes
  (PERFEPP, PERFBOOSTMODE, PROCTHROTTLEMIN/MAX, CPMINCORES): the
  Windows documentation for `powercfg`, the `Processor` subgroup of
  the hidden `Performance` settings.
* Core parking and the CPU sets: `GetSystemCpuSetInformation` and
  `SYSTEM_CPU_SET_INFORMATION` in the Windows API set, which is where
  the parked flag comes from.
* The processor topology on Windows:
  `GetLogicalProcessorInformationEx` with the `RelationProcessorCore`
  relation.

## Licence

GPL-2.0.
