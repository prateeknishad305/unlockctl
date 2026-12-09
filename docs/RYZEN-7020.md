# The Ryzen 7020 / 7030 series (7520U, 7320U, 7730U, 7530U)

## Why the 7520U feels slower than the 7330U

Both are 4 cores / 8 threads at 15 W. The difference is the silicon:

| | Ryzen 5 7520U | Ryzen 3 7330U |
| --- | --- | --- |
| Cores | 4 Zen 2 | 4 Zen 3 |
| L3 cache | 4 MB | 8 MB |
| iGPU | Radeon 610M, RDNA 2, **2 CU** | Radeon Vega, **6 CU** |
| Memory | LPDDR5-5500 | DDR4-3200 / LPDDR4x |

The 610M is a heavily cut down RDNA 2 part with only two compute units.
Per compute unit it is fine, but there are only two of them, and the GPU
also has to share the APU power budget and the system memory bandwidth.
No software can turn 2 CU into 6 CU, and Zen 2 cannot be made to
architecturally behave like Zen 3.

So the gap cannot be closed. What can be closed is the part where the
7520U throws away performance it is allowed to have.

## The cap that actually costs you

A 15 W part ships with a long term power limit of 15 W, even though the
silicon is allowed to burst to 25-30 W. The ladder in the SMU looks like
this:

    PPT LIMIT FAST   30 W   short burst
    PPT LIMIT SLOW   25 W   average
    STAPM LIMIT      15 W   long term, this is the one that binds

In a game the chip boosts to 4.3 GHz, draws the burst allowance, and then
the long term limit clamps it back down to what 15 W allows. The CPU
sustains roughly half the clock it could.

That is a cap, and it can be lifted. The limits live in the SMU, so they
are reached through the SMU, not through an MSR.

## What unlockctl does about it

`unlockctl unlock --profile ryzen-mobile` raises the long term limit up
to the burst limit the firmware already allows. It never asks for more
than the vendor already permits for short bursts, so the power envelope
stays inside what the machine was designed for.

On top of that it sets the performance governor and EPP, turns boost on,
clears the AMD core performance boost disable bit, and raises the AMD GPU
board power cap.

## Installing the SMU backend

The SMU protocol is per family and per step, so unlockctl does not
re-implement it. It drives RyzenAdj, which already does:

```sh
# the SMU access module
git clone https://github.com/amkillam/ryzen_smu
cd ryzen_smu && sudo make dkms-install

# the tool that talks to it
git clone https://github.com/FlyGoat/RyzenAdj
cd RyzenAdj && rm -r win32
cmake -B build -DCMAKE_BUILD_TYPE=Release
make -C build -j"$(nproc)"
sudo cp -v build/ryzenadj /usr/local/bin/
```

Then:

```sh
sudo unlockctl status
sudo unlockctl unlock --profile ryzen-mobile --dry-run
sudo unlockctl unlock --profile ryzen-mobile
```

If the ryzen_smu module is not loaded, RyzenAdj falls back to /dev/mem,
which many kernels restrict. The status output says which one is in use.

## Reading the numbers

`unlockctl status` prints the whole ladder on an AMD machine:

```
    SMU         : Mendocino family, ryzenadj v0.18.0
    STAPM (long term)   : 15.00 W
    PPT slow (average)  : 25.00 W
    PPT fast (burst)    : 30.00 W
    TDC VDD             : 35.0 A
    EDC VDD             : 45.0 A
    Tctl limit          : 94 C
    note          : the long term limit is 15.00 W below the burst limit,
                   so the chip drops back after a second
```

Watch the TDC and EDC lines as well. They are current limits, and if one
of them is below what the raised power limit needs, the current limit
becomes the binding constraint and raising the power limit buys nothing.
Raise those too, with:

```sh
sudo unlockctl unlock --profile ryzen-mobile --tdc-amps 40 --edc-amps 50
```

## The graphics side

The 610M is slow because of its size, but it can still be slow for
unlucky reasons:

* The GPU power cap in hwmon is often left at a low value by the OEM.
  unlockctl raises it to the maximum the driver reports.
* The SMU can cap the graphics clock separately from the CPU. The
  maximum the hardware supports is 1900 MHz; set it with
  `--gfxclk-mhz 1900`.
* The frame buffer carve-out in the BIOS matters. If UMA is pinned to
  16 MB instead of auto, the iGPU runs out of memory. That one is a BIOS
  setting and unlockctl cannot reach it.

## What not to expect

* More than 4 cores of Zen 2 performance. The 7330U has better
  instructions per clock and twice the cache; that gap stays.
* Six compute units of graphics. The 610M has two.
* Higher than 4.3 GHz. The multiplier on this part is locked.
