"""unlockctl - remove vendor-imposed performance caps on Linux.

Two independent things live here:

* GPU  - raise/reset the limits NVIDIA and AMD drivers apply to a card
         (power limit, locked clocks, application clocks, clock ceilings).
* CPU  - release the firmware power/speed caps on Intel and AMD CPUs
         (RAPL PL1/PL2, turbo ratio limits, CPB disable, P-state pinning).

Every action is read-back verified and journalled, so "unlockctl restore"
can put the machine back the way it was.
"""

__version__ = "0.2.0"
__all__ = ["__version__"]
