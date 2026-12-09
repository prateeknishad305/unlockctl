"""Shared execution context.

A Context carries the filesystem root (so tests can use a fake tree), the
journal of applied changes (so "restore" can undo them), a command
runner (so tests can fake nvidia-smi), and the platform (so the Linux
and the Windows backends can be picked).
"""

from __future__ import annotations

from typing import Callable, Optional, Sequence, Tuple

from . import platform, util
from .state import Journal


class Context:
    def __init__(
        self,
        root: str = "/",
        dry_run: bool = False,
        journal: Optional[Journal] = None,
        runner: Optional[Callable[[Sequence[str]], Tuple[int, str, str]]] = None,
        verbose: bool = False,
        allow_msr_write: bool = False,
        allow_smn_write: bool = False,
        platform_name: str = platform.AUTO,
        probe: Optional[Callable[[], dict]] = None,
    ) -> None:
        self.root = root
        self.dry_run = dry_run
        self.journal = journal if journal is not None else Journal()
        self.runner = runner if runner is not None else util.run
        self.verbose = verbose
        self.allow_msr_write = allow_msr_write
        self.allow_smn_write = allow_smn_write
        self.platform = platform.Platform(platform_name)
        # A probe hands over the platform specific topology (Windows has
        # no /sys, so the core audit needs it from somewhere).
        self.probe = probe
        self.actions: list = []

    @property
    def is_linux(self) -> bool:
        return self.platform.is_linux

    @property
    def is_windows(self) -> bool:
        return self.platform.is_windows

    def run(self, cmd: Sequence[str]) -> Tuple[int, str, str]:
        return self.runner(cmd)

    def read_text(self, path: str) -> Optional[str]:
        return util.read_text(path, self.root)

    def write_text(self, path: str, value: str) -> bool:
        if self.dry_run:
            self.note("would write {0} = {1}".format(path, value))
            return True
        return util.write_text(path, value, self.root)

    def record(self, entry: dict) -> None:
        """Journal a change so it can be undone later."""
        self.journal.add(entry)

    def note(self, message: str) -> None:
        self.actions.append({"status": "note", "detail": message})
        if self.verbose:
            print("  . {0}".format(message))

    def act(self, status: str, detail: str) -> None:
        self.actions.append({"status": status, "detail": detail})

    def changed(self, detail: str) -> None:
        self.act("changed", detail)

    def ok(self, detail: str) -> None:
        self.act("ok", detail)

    def skip(self, detail: str) -> None:
        self.act("skipped", detail)

    def unsupported(self, detail: str) -> None:
        self.act("unsupported", detail)

    def error(self, detail: str) -> None:
        self.act("error", detail)
