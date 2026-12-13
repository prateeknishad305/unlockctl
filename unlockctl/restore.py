"""Undo what unlockctl changed.

The journal is replayed in reverse order so that dependent changes are
undone in the right sequence.
"""

from __future__ import annotations

from typing import List

from . import msr, util
from .context import Context
from .state import Journal


def _restore_file(ctx: Context, entry: dict) -> bool:
    path = entry.get("path")
    old = entry.get("old")
    if not path or old is None:
        return False
    if ctx.dry_run:
        ctx.note("would restore {0} = {1}".format(path, old))
        return True
    ok, err = util.write_text_err(path, str(old), ctx.root)
    if not ok:
        ctx.error("cannot restore {0} ({1})".format(path, err))
        return False
    ctx.changed("restored {0} = {1}".format(path, old))
    return True


def _restore_msr(ctx: Context, entry: dict) -> bool:
    address = entry.get("msr")
    old = entry.get("old")
    cpu = entry.get("cpu", 0)
    if address is None or old is None:
        return False
    if ctx.dry_run:
        ctx.note("would restore MSR 0x{0:x} on cpu{1} = {2}".format(address, cpu, old))
        return True
    try:
        handle = msr.open_msr(cpu)
        handle.write(address, old)
    except msr.MsrError as exc:
        ctx.error("cannot restore MSR 0x{0:x}: {1}".format(address, exc))
        return False
    ctx.changed("restored MSR 0x{0:x} on cpu{1}".format(address, cpu))
    return True


def _restore_nvidia_power_limit(ctx: Context, entry: dict) -> bool:
    index = entry.get("index")
    old = entry.get("old")
    if index is None or old is None:
        return False
    if ctx.dry_run:
        ctx.note("would restore the gpu{0} power limit to {1} W".format(index, old))
        return True
    rc, out, err = ctx.run(["nvidia-smi", "-i", str(index), "-pl", "{0:.0f}".format(old)])
    if rc != 0:
        ctx.error("gpu{0}: restoring the power limit failed: {1}".format(index, (err or out).strip()))
        return False
    ctx.changed("gpu{0}: power limit restored to {1:.0f} W".format(index, old))
    return True


def _restore_nvidia_command(ctx: Context, entry: dict) -> bool:
    undo = entry.get("undo") or []
    if not undo:
        return False
    if ctx.dry_run:
        ctx.note("would run: {0}".format(" ".join(undo)))
        return True
    rc, out, err = ctx.run(undo)
    if rc != 0:
        ctx.error("the restore command failed: {0}".format((err or out).strip()))
        return False
    ctx.changed("ran: {0}".format(" ".join(undo)))
    return True


def _restore_amdgpu_od(ctx: Context, entry: dict) -> bool:
    path = entry.get("path")
    commands = entry.get("restore") or []
    if not path or not commands:
        return False
    if ctx.dry_run:
        ctx.note("would write {0}: {1}".format(path, "; ".join(commands)))
        return True
    for command in commands:
        ok, err = util.write_text_err(path, command, ctx.root)
        if not ok:
            ctx.error("cannot restore the overdrive ceilings ({0})".format(err))
            return False
    ctx.changed("restored the amdgpu clock ceilings on {0}".format(path))
    return True


def _restore_smu(ctx: Context, entry: dict) -> bool:
    """Put an SMU limit back the way the firmware had it."""
    from . import smu

    param = entry.get("parameter")
    old = entry.get("old")
    if not param or old is None:
        return False
    binary = smu.find_ryzenadj(ctx)
    if not binary:
        ctx.error("smu: ryzenadj is not installed, cannot restore {0}".format(param))
        return False
    value = smu._cli_value(param, old)
    if ctx.dry_run:
        ctx.note("would restore {0} = {1}".format(param, value))
        return True
    rc, out, err = ctx.run([binary, "--{0}={1}".format(param, value)])
    if rc != 0:
        ctx.error(
            "smu: restoring {0} failed: {1}".format(param, (err or out).strip())
        )
        return False
    ctx.changed("smu: {0} restored to {1}".format(param, old))
    return True


def _restore_smn_core_mask(ctx: Context, entry: dict) -> bool:
    """The SMU core mask lives in volatile registers."""
    register = entry.get("register")
    old = entry.get("old")
    if register is None or old is None:
        return False
    ctx.note(
        "cores: the core mask at 0x{0:X} was 0x{1:08X} - the SMU keeps that in "
        "volatile registers, so a power cycle puts the factory value back".format(
            register, old
        )
    )
    return True


def _restore_powercfg(ctx: Context, entry: dict) -> bool:
    """Put a processor power plan setting back the way it was."""
    from . import windows

    alias = entry.get("alias")
    old = entry.get("old")
    if alias is None or old is None:
        return False
    if ctx.dry_run:
        ctx.note("would restore {0} = {1}".format(alias, old))
        return True
    rc, out, err = ctx.run(
        [
            windows.POWERCFG,
            "/setacvalueindex",
            windows.SCHEME_CURRENT,
            windows.SUB_PROCESSOR,
            str(alias),
            str(old),
        ]
    )
    if rc != 0:
        ctx.error("powercfg: restoring {0} failed: {1}".format(alias, (err or out).strip()))
        return False
    ctx.run([windows.POWERCFG, "/setactive", windows.SCHEME_CURRENT])
    ctx.changed("powercfg: {0} restored to {1}".format(alias, old))
    return True


HANDLERS = {
    "file": _restore_file,
    "msr": _restore_msr,
    "nvidia_power_limit": _restore_nvidia_power_limit,
    "nvidia_command": _restore_nvidia_command,
    "amdgpu_od": _restore_amdgpu_od,
    "smu": _restore_smu,
    "smn_core_mask": _restore_smn_core_mask,
    "powercfg": _restore_powercfg,
}


def restore(ctx: Context, journal: Journal) -> int:
    """Replay the journal in reverse. Returns the number of restored entries."""
    restored = 0
    for entry in reversed(journal.entries):
        handler = HANDLERS.get(entry.get("type"))
        if handler is None:
            ctx.skip("no handler for journal entry type {0!r}".format(entry.get("type")))
            continue
        if handler(ctx, entry):
            restored += 1
    return restored
