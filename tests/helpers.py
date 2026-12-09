"""Test helpers: fake sysfs trees and fake command runners."""

from __future__ import annotations

import os
from typing import Dict, List, Sequence, Tuple

from unlockctl.context import Context


def path_in(root: str, path: str) -> str:
    """Join a rooted path the same way the tool does."""
    return os.path.join(root, path.lstrip("/"))


def make_tree(root: str, files: Dict[str, str]) -> str:
    """Create a fake root with the given files."""
    for path, content in files.items():
        full = path_in(root, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as fh:
            fh.write(content)
    return root


class FakeRunner:
    """A command runner that replays canned answers.

    Responses are matched on a tuple of tokens, so a test can register
    ("nvidia-smi", "-i", "0", "-pl") and get the same answer back.
    """

    def __init__(self, responses: Dict[Tuple[str, ...], Tuple[int, str, str]] = None) -> None:
        self.responses = responses or {}
        self.calls: List[List[str]] = []

    def __call__(self, cmd: Sequence[str]) -> Tuple[int, str, str]:
        cmd = list(cmd)
        self.calls.append(cmd)
        for key, value in self.responses.items():
            if tuple(cmd[: len(key)]) == tuple(key):
                return value
        return 0, "", ""

    def called(self, *prefix: str) -> bool:
        return any(tuple(call[: len(prefix)]) == tuple(prefix) for call in self.calls)


def make_ctx(
    root: str = "/",
    runner=None,
    dry_run: bool = False,
    allow_msr: bool = False,
    allow_smn: bool = False,
    platform_name: str = "linux",
    probe=None,
) -> Context:
    return Context(
        root=root,
        dry_run=dry_run,
        runner=runner,
        allow_msr_write=allow_msr,
        allow_smn_write=allow_smn,
        platform_name=platform_name,
        probe=probe,
    )


class FakeMsr:
    """In-memory MSR backend."""

    def __init__(self, values: Dict[int, int] = None) -> None:
        self.values = dict(values or {})
        self.writes: List[Tuple[int, int]] = []

    def read(self, msr: int) -> int:
        return self.values.get(msr, 0)

    def write(self, msr: int, value: int) -> None:
        self.writes.append((msr, value))
        self.values[msr] = value


def summary(ctx: Context) -> Dict[str, str]:
    """Map of status -> detail for the actions a context collected."""
    out: Dict[str, str] = {}
    for action in ctx.actions:
        out[action["status"]] = action["detail"]
    return out
