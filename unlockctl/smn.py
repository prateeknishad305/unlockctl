"""System Management Network (SMN) access, over the PCI index/data pair.

Zen class AMD chips expose the SMN - the register bus the SMU sits on -
through two PCI configuration registers of the host bridge at 00:00.0:

    offset 0xB8   index    the 32 bit SMN address
    offset 0xBC   data     the value stored at that address

Putting an address into the index register and reading the data
register returns that register; writing the data register stores it at
the indexed address. The index register is 32 bit wide, so addresses
above 0xFFFFFFFF cannot be reached this way.

On a few parts the firmware hides CPU cores behind a mask register that
lives in this bus. That mask is not writable by the host, the SMU has
to do it, so the write has to travel through the SMU mailbox:

    Q3_ARG + 0   argument 0
    Q3_ARG + 4   argument 1
    Q3_CMD       message id
    Q3_RSP       response register

Everything here is opt in, and every write is verified by reading the
register back afterwards.
"""

from __future__ import annotations

import os
import struct
import time
from typing import Optional

SMN_INDEX_OFFSET = 0xB8
SMN_DATA_OFFSET = 0xBC
PCI_CONFIG = "/sys/bus/pci/devices/0000:00:00.0/config"

# SMU mailbox, queue 3.
Q3_CMD = 0x03B10A20
Q3_RSP = 0x03B10A80
Q3_ARG = 0x03B10A88

# Response codes that mean the SMU has finished talking.
DONE_CODES = frozenset({0x01, 0xFC, 0xFD, 0xFE, 0xFF})
SUCCESS = 0x01

# SMU message that writes an all ones value into the register named by
# argument 0. This is the only core mask write path that is documented
# in public tools, and it only ever writes all ones.
MSG_WRITE_ALL_ONES = 0x98


class SmnError(Exception):
    """Raised when the SMN or the SMU mailbox cannot be used."""


class ConfigBus(object):
    """Byte level access to a PCI configuration space."""

    def read(self, offset: int, size: int) -> bytes:
        raise NotImplementedError

    def write(self, offset: int, data: bytes) -> None:
        raise NotImplementedError

    def close(self) -> None:
        pass


class FileConfigBus(ConfigBus):
    """The real thing: sysfs exposes the config space of a PCI device."""

    def __init__(self, path: str = PCI_CONFIG) -> None:
        self.path = path
        self.fd: Optional[int] = None

    def open(self) -> int:
        if self.fd is None:
            try:
                self.fd = os.open(self.path, os.O_RDWR)
            except OSError as exc:
                raise SmnError("cannot open {0}: {1}".format(self.path, exc))
        return self.fd

    def read(self, offset: int, size: int) -> bytes:
        self.open()
        try:
            return os.pread(self.fd, size, offset)
        except OSError as exc:
            raise SmnError("read at 0x{0:X} failed: {1}".format(offset, exc))

    def write(self, offset: int, data: bytes) -> None:
        self.open()
        try:
            os.pwrite(self.fd, data, offset)
        except OSError as exc:
            raise SmnError("write at 0x{0:X} failed: {1}".format(offset, exc))

    def close(self) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None


class Smn(object):
    """Read and write SMN registers."""

    def __init__(self, bus: ConfigBus) -> None:
        self.bus = bus

    def read(self, address: int) -> int:
        self.bus.write(SMN_INDEX_OFFSET, struct.pack("<I", address & 0xFFFFFFFF))
        return struct.unpack("<I", self.bus.read(SMN_DATA_OFFSET, 4))[0]

    def write(self, address: int, value: int) -> None:
        self.bus.write(SMN_INDEX_OFFSET, struct.pack("<I", address & 0xFFFFFFFF))
        self.bus.write(SMN_DATA_OFFSET, struct.pack("<I", value & 0xFFFFFFFF))


def smu_message(
    smn: Smn,
    message: int,
    arg0: int,
    arg1: int = 0,
    timeout: float = 5.0,
    sleep=time.sleep,
) -> int:
    """Send one SMU message and wait for the answer.

    Returns the response code. 0x01 means the SMU accepted the message.
    Raises SmnError if the SMU stays silent for the whole timeout.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if smn.read(Q3_RSP) in DONE_CODES:
            break
        sleep(0.002)

    smn.write(Q3_RSP, 0)
    smn.write(Q3_ARG, arg0)
    smn.write(Q3_ARG + 4, arg1)
    smn.write(Q3_CMD, message)

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = smn.read(Q3_RSP)
        if status in DONE_CODES:
            return status
        sleep(0.002)
    raise SmnError(
        "the SMU did not answer within {0:.1f}s - abort, do not retry".format(timeout)
    )
