# CPU cores: what "dead core" actually means

Four different things get called a dead core, and only three of them can
be brought back from a running system.

| What you see | What it is | Can it come back? |
| --- | --- | --- |
| One thread per core | SMT is switched off in the BIOS or by the kernel | yes, but not from this tool |
| `cpuN/online` reads 0 | the kernel took the CPU offline | yes, `unlockctl cores enable-offline` |
| The machine is slower than it should be, and no core is missing | the operating system parked the idle cores | yes, `unlockctl cores recover` |
| Gaps in the core ids and the APIC ids | the firmware never enumerated those cores | only on the rare part that gates its cores behind a soft mask |

Start with the audit:

```sh
sudo unlockctl cores status
```

```
CPU cores
  model      : AMD Ryzen 3 7330U with Radeon 6 Graphics
  visible    : 4 core(s), 8 thread(s), 2 thread(s) per core
  smt        : on
  verdict    : every core the platform exposes is online
```

The verdict can also be "unknown": that is when the kernel's CPU
list and the sysfs topology do not agree, which happens in containers and
in some VMs. Take the core count with a grain of salt there.

## 1. SMT is switched off

The core is alive, only its second hardware thread is hidden. The audit
reports one thread per core, and the kernel's own numbers confirm it
(`siblings` equal to `cpu cores`).

This is a setting, not a fault:

* in the BIOS: "SMT Control", "Active Processor Cores", or on AMD
  laptops "SMT" under the CPU options,
* in the kernel command line: `nosmt`, or `mitigations=off`,
* `/sys/devices/system/cpu/smt/active` reads `off`.

unlockctl does not write an MSR for this. There is no register in the
Linux kernel headers for it, and guessing an address is how machines get
to sit at a "Performance state" they never asked for. Fix it where it
was set.

## 2. A CPU was taken offline

`/sys/devices/system/cpu/cpuN/online` reads 0 for that CPU. It is
still there, the kernel just parked it (hotplug, a power manager, a
laptop lid policy).

```sh
sudo unlockctl cores enable-offline
sudo unlockctl restore            # put them back offline
```

The write is journalled like every other change, and `unlockctl restore`
sets the CPU back offline.

## 3. A core parked by the operating system

Windows parks the cores it thinks are idle. The core is not missing and
nothing is wrong: the operating system put it to sleep because nothing
was using it, and it only wakes up when it feels like it. A game that
touches four cores gets four cores even on a sixteen core chip, and the
symptom looks exactly like a dead core.

The audit finds the parked cores through the CPU set information, where
every logical processor carries a parked flag:

```
  [parked_cores] 2 core(s) are parked by the operating system
      -> unlockctl cores recover - the operating system parks idle cores and
         a game that only touches a few of them gets a fraction of the chip
```

The fix is in the power plan: `CPMINCORES` is the minimum number of
cores that stay out of the parking state, and zero means no core is
parked.

```sh
sudo unlockctl cores recover
sudo unlockctl restore            # put the power plan back
```

Linux parks nothing, so on Linux there is nothing to do here.

## 4. The core was never enumerated

This is the real "dead core". The gaps show up in the topology:

```
  visible    : 6 core(s), 12 thread(s), 2 thread(s) per core
  verdict    : the firmware never enumerated some cores

  [missing_cores] package 0 is missing core id(s) 3; APIC id(s) 6, 7 are missing
      -> these cores were never enumerated, so no MSR or sysfs write can bring
         them back; check the BIOS for a core count setting, and see docs/CORES.md
```

One core missing per CCX, symmetrically, is the fingerprint of a part
that was down-cored: either the vendor fused those cores off, or the
part was built that way for the product.

### The fuse

AMD down-cores parts at the factory. The PSP and the SMU park the extra
cores at reset, before the BIOS gets a say, and the BIOS logs something
like "already down cored, skip down core function". A fuse cannot be
undone by software, and the only theoretical route - patching AGESA and
reflashing the SPI chip - is exactly the thing unlockctl will not do.
A BIOS "core count" setting, if the board offers one, is the sane way.

### The soft mask

A few parts keep their cores behind a *writable* mask instead of a
fuse. The PS5 derived BC-250 console APU is the well documented one: a
byte wide bitmask in the System Management Network, one bit per core,
that the SMU can rewrite through mailbox message 0x98. The mask reads
0x77 there (six of eight cores) and the SMU can set it to 0xFF.

If your chip has such a mask:

```sh
sudo unlockctl --allow-smn-write cores unlock-smn --mask-reg 0x5A870
sudo reboot
```

Before writing, unlockctl checks that the register it was pointed at
looks like a core mask: the number of bits set has to match the number
of cores the operating system can see. If it does not, the write is
refused unless you pass `--force`. After the write the register is read
back, and the SMU answer is checked. A mask that does not take is
reported as an error, not as a success.

Things worth knowing:

* the mask lives in volatile SMU registers, so a **power cycle** puts
  the factory value back - a warm reboot keeps the unlock,
* the new cores show up after the reboot, because the firmware
  re-enumerates them at that point,
* a core that was disabled for a reason may be unstable. Stress test
  before you trust it, and remember that `unlockctl restore` cannot undo
  it: only a power cycle can,
* this needs `--allow-smn-write` and root, because it writes to the
  host bridge's configuration space.

## Finding the mask address for your own chip

unlockctl does not carry a table of mask addresses, because the address
is per silicon and a wrong one can upset the SMU. The way to find it:

1. Look at what the SMU says about itself. The SMN address space is
   reachable through the PCI index/data pair at offsets 0xB8 and 0xBC of
   device 00:00.0, which is how the tool reads it.
2. Look for a byte wide register whose bits count matches the number of
   cores you can see, with the missing bits in a symmetric pattern.
3. Check the BIOS dump for the downcore token, or ask in the community
   for the chip. The BC-250 projects document the whole path.

## Recovering the cores

`cores recover` walks the ladder of everything this machine can fix, in
the order that costs the least:

```sh
sudo unlockctl cores recover
sudo unlockctl cores recover --mask-reg 0x5A870 --allow-smn-write
```

1. an offline CPU comes back online,
2. the operating system stops parking cores,
3. the SMU core mask is written, when you name the register.

It reports what came back, and everything it changed is journalled, so
`unlockctl restore` puts the machine back the way it was.

## Simulating chips

The interesting parts of this talk to hardware no test machine has: an
SMN, an SMU mailbox, a topology with holes in it. So the tool ships a
simulator that builds those in a throwaway directory and runs a whole
range of chips through the audit:

```sh
python3 -m unlockctl.simulate
```

```
chip                                                       verdict        expected       result
--------------------------------------------------------------------------------------------------------
Ryzen 7 5800X, everything enabled                          complete       complete       PASS
Ryzen 3 7330U, SMT switched off in the BIOS                smt_off        smt_off        PASS
Ryzen 3 7330U, two CPUs taken offline                      offline_cpus   offline_cpus   PASS
                                                              offline CPUs left: none
Ryzen 5 5600X, CPUs taken offline in the middle            offline_cpus   offline_cpus   PASS
                                                              offline CPUs left: none
BC-250 (PS5 APU), one core per CCX hidden                  missing_cores  missing_cores  PASS
BC-250, SMU mask 0x77 released through the SMU             missing_cores  missing_cores  PASS
                                                              mask 0x77 -> 0xFF (written)
BC-250, mask that does not match the core count            missing_cores  missing_cores  PASS
                                                              mask 0x55 -> 0x55 (left alone)
BC-250, mask written anyway with --force                   missing_cores  missing_cores  PASS
                                                              mask 0x55 -> 0xFF (written)
BC-250, the SMU refuses the message                        missing_cores  missing_cores  PASS
                                                              mask 0x77 -> 0x77 (left alone)
a container where the CPU list and the topology disagree   unknown        unknown        PASS
Intel Core i7-13700H, E-cores switched off                 complete       complete       PASS

11 of 11 simulated chips behaved as expected
```

The simulator models the SMN index/data pair and the SMU mailbox at the
register level, so the byte sequence the tool sends over the PCI config
space is the sequence that gets checked.

It also runs a whole range of machines through the gaming profile, with
a fake `nvidia-smi`, a fake `ryzenadj` and a fake `powercfg` that
really do what they are told, and reports the performance difference the
unlock makes:

```
gaming machines
Ryzen 7 5800X + RTX 3070, desktop            threads 14 -> 16   cores 7 -> 8     gpu +70 W      PASS
Ryzen 3 7330U + Radeon 610M, thin and light  threads 8 -> 8     cores 4 -> 4     gpu +0 W       PASS
i7-12700H + RTX 3060, laptop                 threads 12 -> 12   cores 6 -> 6     gpu +35 W      PASS
Ryzen 7 5800X on Windows 11, cores parked    threads 12 -> 16   cores 6 -> 8     gpu +70 W      PASS

4 of 4 gaming machines behaved as expected
```

## Sources

* SMN access through the PCI index/data pair (0xB8 / 0xBC) and the SMU
  mailbox layout: the AMD Family 17h Programmers Reference, and the
  public BC-250 unlock projects.
* The core presence mask and SMU message 0x98:
  <https://github.com/rw-r-r-0644/bc250-core-unlock> and
  <https://github.com/GabriWar/bc250-core-cu-unlock>.
* The fuse argument, from a BIOS dump analysis:
  <https://github.com/DeDuplicate/AMD-BC-250_CPU-REASEARCH>.
* Core offline handling in the kernel:
  <https://docs.kernel.org/arch/x86/amd-debugging.html>.
