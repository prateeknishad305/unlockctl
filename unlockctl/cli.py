"""Command line interface."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import List, Optional

from . import __version__, cores, platform, profiles, restore, smu, status, util
from .context import Context
from .state import Journal, JournalError

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_PARTIAL = 2

DEFAULT_STATE_DIR = "/var/lib/unlockctl"

ICONS = {
    "changed": "*",
    "ok": "=",
    "skipped": "-",
    "unsupported": "?",
    "error": "!",
    "note": ".",
}


def _make_context(args) -> Context:
    return Context(
        root=args.root,
        dry_run=args.dry_run,
        journal=Journal(),
        verbose=args.verbose,
        allow_msr_write=args.allow_msr_write,
        allow_smn_write=args.allow_smn_write,
        platform_name=getattr(args, "platform", platform.AUTO),
    )


def _save_journal(ctx: Context, args) -> bool:
    """Save the undo journal. Say so loudly when that fails, because the changes are already applied."""
    path = os.path.join(args.state_dir, "state.json")
    # Earlier runs may not have been undone yet. Keep their entries, oldest first,
    # because restore replays in reverse and must end at the original values.
    try:
        earlier = Journal.load(path).entries
    except JournalError as exc:
        backup = "{0}.damaged-{1}".format(path, int(time.time()))
        try:
            os.replace(path, backup)
            print("WARNING: {0}; moved it to {1}".format(exc, backup), file=sys.stderr)
        except OSError:
            print("WARNING: {0}; it will be overwritten".format(exc), file=sys.stderr)
        earlier = []
    merged = Journal(entries=earlier + ctx.journal.entries)
    if merged.save(path):
        ctx.journal.path = path
        print("")
        print(
            "{0} change(s) recorded in {1} ({2} in total). Undo with: unlockctl restore".format(
                len(ctx.journal), path, len(merged)
            )
        )
        return True
    ctx.journal.error = merged.error
    print("", file=sys.stderr)
    print(
        "ERROR: the changes above were applied but the undo journal could not be written to {0}: {1}".format(
            path, ctx.journal.error or "unknown error"
        ),
        file=sys.stderr,
    )
    print(
        "'unlockctl restore' will NOT be able to undo them. Save this record to undo them by hand:",
        file=sys.stderr,
    )
    print(ctx.journal.to_json(), file=sys.stderr)
    return False


def _print_actions(ctx: Context) -> None:
    for action in ctx.actions:
        print("  {0} {1}".format(ICONS.get(action["status"], " "), action["detail"]))


def cmd_status(args) -> int:
    ctx = _make_context(args)
    report = status.collect(ctx)
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print(status.render(report))
    return EXIT_OK


def cmd_unlock(args) -> int:
    ctx = _make_context(args)
    profile = args.profile or "gaming"

    print("unlockctl {0} - profile: {1}".format(__version__, profile))
    if ctx.dry_run:
        print("(dry run: nothing is written)")

    errors = 0
    for name, step in profiles.steps_for(profile, ctx.platform.name):
        print("")
        print("[{0}]".format(name))
        before = len(ctx.actions)
        try:
            step(ctx)
        except Exception as exc:  # one broken step must not stop the others
            ctx.error("{0}: {1}".format(name, exc))
        for action in ctx.actions[before:]:
            print("  {0} {1}".format(ICONS.get(action["status"], " "), action["detail"]))
            if action["status"] == "error":
                errors += 1

    if any(
        value is not None
        for value in (
            args.ppt_watts,
            args.tdc_amps,
            args.edc_amps,
            args.tctl_temp,
            args.gfxclk_mhz,
        )
    ):
        print("")
        print("[smu-overrides]")
        before = len(ctx.actions)
        try:
            smu.apply(
                ctx,
                ppt_watts=args.ppt_watts,
                tdc_amps=args.tdc_amps,
                edc_amps=args.edc_amps,
                tctl_temp=args.tctl_temp,
                gfxclk_mhz=args.gfxclk_mhz,
            )
        except Exception as exc:
            ctx.error("smu-overrides: {0}".format(exc))
        for action in ctx.actions[before:]:
            print("  {0} {1}".format(ICONS.get(action["status"], " "), action["detail"]))
            if action["status"] == "error":
                errors += 1

    if ctx.dry_run:
        print("")
        print("(dry run: no changes were written)")
        return EXIT_OK

    saved = True
    if len(ctx.journal):
        saved = _save_journal(ctx, args)

    if errors:
        print("")
        print("{0} step(s) reported an error.".format(errors))
    if not saved:
        return EXIT_ERROR
    return EXIT_PARTIAL if errors else EXIT_OK


def cmd_restore(args) -> int:
    ctx = _make_context(args)
    path = args.journal or os.path.join(args.state_dir, "state.json")
    try:
        journal = Journal.load(path)
    except JournalError as exc:
        print("ERROR: {0}".format(exc), file=sys.stderr)
        print("The file was left untouched so it can be inspected or repaired.", file=sys.stderr)
        return EXIT_ERROR
    if not len(journal):
        print("nothing to restore: {0} is empty or missing".format(path))
        return EXIT_OK
    print("restoring {0} change(s) from {1}".format(len(journal), path))
    if ctx.dry_run:
        print("(dry run: nothing is written)")
    count = restore.restore(ctx, journal)
    print("restored {0} of {1} change(s)".format(count, len(journal)))
    if count == len(journal) and not ctx.dry_run:
        try:
            os.remove(path)
        except OSError:
            pass
    return EXIT_OK if count == len(journal) else EXIT_PARTIAL


def cmd_profiles(args) -> int:
    for name, entry in profiles.PROFILES.items():
        print(name)
        print("  {0}".format(entry["description"]))
        for step_name, _ in entry["steps"]:
            print("    - {0}".format(step_name))
        if entry.get("needs_msr"):
            print("    (needs --allow-msr-write)")
        print("")
    return EXIT_OK


def cmd_cores(args) -> int:
    ctx = _make_context(args)
    command = getattr(args, "cores_command", None) or "status"

    if command == "status":
        report = cores.audit(cores.read_topology(ctx))
        if args.json:
            print(json.dumps(report, indent=2, default=str))
        else:
            print(cores.render(report))
        return EXIT_OK

    print("unlockctl {0} - cores: {1}".format(__version__, command))
    if ctx.dry_run:
        print("(dry run: nothing is written)")

    if command == "enable-offline":
        cores.enable_offline(ctx)
    elif command == "recover":
        register = int(args.mask_reg, 0) if getattr(args, "mask_reg", None) else None
        result = cores.recover(ctx, register=register, force=getattr(args, "force", False))
        print("")
        print("recovery: {0}".format(cores.render_recovery(result)))
    elif command == "unlock-smn":
        register = int(args.mask_reg, 0)
        print("the core mask is read from SMN 0x{0:X}".format(register))
        print("this write is volatile: a power cycle puts the factory mask back")
        cores.unlock_cores_via_smn(ctx, register, force=args.force)
    else:
        print("unknown cores command: {0}".format(command))
        return EXIT_ERROR

    _print_actions(ctx)

    if ctx.dry_run:
        print("")
        print("(dry run: no changes were written)")
        return EXIT_OK

    saved = True
    if len(ctx.journal):
        saved = _save_journal(ctx, args)

    errors = sum(1 for action in ctx.actions if action["status"] == "error")
    if errors:
        print("")
        print("{0} step(s) reported an error.".format(errors))
    if not saved:
        return EXIT_ERROR
    return EXIT_PARTIAL if errors else EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="unlockctl",
        description="Remove the performance caps NVIDIA, AMD and CPU firmware put on a machine.",
    )
    parser.add_argument("--version", action="version", version="unlockctl {0}".format(__version__))
    parser.add_argument(
        "--root", default="/", help="treat this directory as / (used by the test suite)"
    )
    parser.add_argument(
        "--state-dir", default=DEFAULT_STATE_DIR, help="where the undo journal is kept"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="show what would change, change nothing"
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="extra detail")
    parser.add_argument(
        "--platform",
        choices=list(platform.NAMES),
        default=platform.AUTO,
        help="which platform to work as: auto, linux or windows",
    )
    parser.add_argument(
        "--allow-msr-write",
        action="store_true",
        help="permit raw MSR writes (needs root and msr.allow_writes=on)",
    )
    parser.add_argument(
        "--allow-smn-write",
        action="store_true",
        help="permit SMU/SMN writes (needs root; used by 'cores unlock-smn')",
    )
    parser.add_argument("--json", action="store_true", help="machine readable output (status)")

    sub = parser.add_subparsers(dest="command")

    status_parser = sub.add_parser("status", help="show the current caps")
    status_parser.add_argument("--json", action="store_true", help="machine readable output")
    status_parser.set_defaults(func=cmd_status)

    unlock = sub.add_parser("unlock", help="remove the caps")
    unlock.add_argument(
        "--profile", choices=sorted(profiles.PROFILES.keys()), help="preset to apply"
    )
    unlock.add_argument(
        "--ppt-watts", type=float, help="AMD SMU package power limit in watts"
    )
    unlock.add_argument(
        "--tdc-amps", type=float, help="AMD SMU sustained current limit in amps"
    )
    unlock.add_argument(
        "--edc-amps", type=float, help="AMD SMU peak current limit in amps"
    )
    unlock.add_argument("--tctl-temp", type=int, help="AMD SMU temperature limit in C")
    unlock.add_argument(
        "--gfxclk-mhz", type=int, help="AMD SMU maximum graphics clock in MHz"
    )
    unlock.set_defaults(func=cmd_unlock)

    restore_parser = sub.add_parser("restore", help="put the caps back")
    restore_parser.add_argument("--journal", help="journal file to replay")
    restore_parser.set_defaults(func=cmd_restore)

    cores_parser = sub.add_parser(
        "cores", help="audit the CPU cores and bring back the ones that can come back"
    )
    cores_sub = cores_parser.add_subparsers(dest="cores_command")
    cores_sub.add_parser(
        "status", help="show the core topology and what is missing"
    ).set_defaults(func=cmd_cores)
    cores_sub.add_parser(
        "enable-offline", help="bring CPUs that were taken offline back online"
    ).set_defaults(func=cmd_cores)
    recover_parser = cores_sub.add_parser(
        "recover",
        help="try every core restoration this machine supports",
    )
    recover_parser.add_argument(
        "--mask-reg",
        help="SMN address of the core presence mask, for example 0x5A870",
    )
    recover_parser.add_argument(
        "--force",
        action="store_true",
        help="write the mask even when it does not match the visible core count",
    )
    recover_parser.set_defaults(func=cmd_cores)
    smn_parser = cores_sub.add_parser(
        "unlock-smn", help="ask the SMU to release cores hidden behind a mask"
    )
    smn_parser.add_argument(
        "--mask-reg",
        required=True,
        help="SMN address of the core presence mask, for example 0x5A870",
    )
    smn_parser.add_argument(
        "--force",
        action="store_true",
        help="write the mask even when it does not match the visible core count",
    )
    smn_parser.set_defaults(func=cmd_cores)
    cores_parser.set_defaults(func=cmd_cores)

    sub.add_parser("profiles", help="list the presets").set_defaults(func=cmd_profiles)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return EXIT_OK
    if args.command in ("unlock", "restore") or (
        args.command == "cores"
        and getattr(args, "cores_command", None) in ("enable-offline", "recover")
    ):
        try:
            os.makedirs(args.state_dir, exist_ok=True)
        except OSError as exc:
            print("cannot create the state directory {0}: {1}".format(args.state_dir, exc))
            return EXIT_ERROR
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("")
        print("interrupted")
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
