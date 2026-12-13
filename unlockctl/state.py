"""Journal of applied changes, used by "unlockctl restore".

Each entry is a plain dict so the journal can be stored as JSON and
replayed after a reboot.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from typing import List, Optional

DEFAULT_PATH = "/var/lib/unlockctl/state.json"


class JournalError(Exception):
    """The journal exists but cannot be read, so it must not be treated as empty."""


class Journal:
    def __init__(self, entries: Optional[List[dict]] = None, path: Optional[str] = None) -> None:
        self.entries: List[dict] = list(entries or [])
        self.path = path
        self.error: Optional[str] = None

    def add(self, entry: dict) -> None:
        entry = dict(entry)
        entry.setdefault("ts", time.time())
        self.entries.append(entry)

    def __len__(self) -> int:
        return len(self.entries)

    def to_json(self) -> str:
        return json.dumps({"version": 1, "entries": self.entries}, indent=2)

    def save(self, path: Optional[str] = None) -> bool:
        """Write the journal atomically. On failure return False and set self.error.

        The data goes to a temporary file in the same directory, is flushed to
        disk and then renamed over the target, so a crash or power cut leaves
        either the old journal or the new one, never half of one.
        """
        target = path or self.path
        self.error = None
        if not target:
            self.error = "no journal path given"
            return False
        tmp_path = None
        try:
            parent = os.path.dirname(target) or "."
            os.makedirs(parent, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=parent)
            with os.fdopen(fd, "w") as fh:
                fh.write(self.to_json())
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, target)
            tmp_path = None
            try:
                dir_fd = os.open(parent, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
        except OSError as exc:
            self.error = str(exc)
            return False
        finally:
            if tmp_path:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
        self.path = target
        return True

    @classmethod
    def load(cls, path: str) -> "Journal":
        """Read a journal. A missing file is an empty journal; a damaged one raises."""
        try:
            with open(path, "r") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return cls(path=path)
        except (OSError, ValueError) as exc:
            raise JournalError("cannot read journal {0}: {1}".format(path, exc))
        entries = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
            raise JournalError("journal {0} is damaged: no valid entry list".format(path))
        return cls(entries=entries, path=path)
