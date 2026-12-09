# Windows

unlockctl was a Linux tool. It now runs on Windows too, because the
caps a player runs into are the same caps on both systems - they just
live behind different doors.

Linux reaches the CPU through cpufreq, model specific registers and the
SMU. Windows has none of those. What Windows has is the power plan, and
the power plan is where the interesting caps live.

## What works

| Cap | How Windows reaches it | What unlockctl does |
| --- | --- | --- |
| Energy performance preference | `powercfg`, PERFEPP | sets it to performance (0) |
| Boost mode | `powercfg`, PERFBOOSTMODE | sets it to aggressive (2) |
| Minimum processor state | `powercfg`, PROCTHROTTLEMIN | sets it to 100% |
| Maximum processor state | `powercfg`, PROCTHROTTLEMAX | sets it to 100% |
| Core parking | `powercfg`, CPMINCORES | sets it to 0, so no core is parked |
| GPU power limit | `nvidia-smi -pl` | raises it to the driver maximum |
| GPU application clocks | `nvidia-smi -rac` | resets them to the default |
| GPU locked clocks | `nvidia-smi -rgc` / `-rmc` | removes the lock |
| GPU persistence | `nvidia-smi -pm` | turns it on |
| AMD SMU power limits | `ryzenadj.exe` | raises the long term limit to the burst limit |

## What does not work, and why

| Cap | Why not |
| --- | --- |
| Raw MSR writes (PL1/PL2 through MSR 0x610, the turbo ratios, HWCR) | Windows has no `/dev/cpu/N/msr`; the tool reports these as unavailable instead of pretending |
| The SMN core mask | Windows exposes no equivalent of the host bridge index/data pair |
| AMD GPU power cap and overdrive | those live in the amdgpu sysfs interface, which is a Linux thing |
| Intel RAPL limits through powercap | Linux only; on Windows the power plan is the supported path |

Nothing is skipped quietly. A cap that cannot be reached on this
platform is reported as unavailable.

## Use

```sh
python3 -m unlockctl status
python3 -m unlockctl unlock --profile gaming
python3 -m unlockctl restore
```

The tool picks the platform by itself. `--platform windows` forces the
Windows path, which is what the test suite uses.

## Core parking, and the "dead core" on Windows

Windows parks the cores it thinks are idle. A game that only ever
touches four of them gets four cores even on a sixteen core chip, and
the symptom looks exactly like a dead core: the machine is slower than
it should be and nothing in the BIOS explains it.

`unlockctl cores status` reports the parked cores, and
`unlockctl cores recover` stops the parking:

```sh
sudo unlockctl cores status
sudo unlockctl cores recover
```

The recovery walks every path the machine supports, in the order that
costs the least:

1. bring an offline CPU back online,
2. stop the operating system parking cores,
3. write the SMU core mask, when you name the register and pass
   `--allow-smn-write`.

It reports what came back, and everything it changed is journalled, so
`unlockctl restore` puts the power plan back the way it was.

## The power plan, by hand

The tool changes four or five settings and then reactivates the plan.
If you would rather look first:

```sh
powercfg /getactivescheme
powercfg /query SCHEME_CURRENT SUB_PROCESSOR PERFBOOSTMODE
powercfg /query SCHEME_CURRENT SUB_PROCESSOR CPMINCORES
```

The values unlockctl asks for:

| Setting | Value | Meaning |
| --- | --- | --- |
| PERFEPP | 0 | performance |
| PERFBOOSTMODE | 2 | aggressive boost |
| PROCTHROTTLEMIN | 100 | never below full clock |
| PROCTHROTTLEMAX | 100 | never above full clock |
| CPMINCORES | 0 | no core stays parked |

## Restore

Every power plan change is journalled, and `unlockctl restore` writes
the old values back:

```sh
sudo unlockctl restore
```

## Sources

* The processor power plan settings and their GUIDs: the Windows
  documentation for `powercfg`, the `Processor` subgroup of the
  hidden `Performance` settings.
* Core parking and the CPU set information: `GetSystemCpuSetInformation`
  and `SYSTEM_CPU_SET_INFORMATION` in the Windows API set, which is
  where the parked flag comes from.
* The processor topology: `GetLogicalProcessorInformationEx` with the
  `RelationProcessorCore` relation.
* The NVIDIA options: the `nvidia-smi` man page.
* The SMU power limits: <https://github.com/FlyGoat/RyzenAdj>, which
  ships a `ryzenadj.exe` for Windows and takes the same options.
