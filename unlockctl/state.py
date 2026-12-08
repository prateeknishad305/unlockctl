"""Journal of applied changes, used by "unlockctl restore".

Each entry is a plain dict so the journal can be stored as JSON and
replayed after a reboot.
"""

from __future__ import annotations

import json
import os
import time
from typing import List, Optional

DEFAULT_PATH = "/var/lib/unlockctl/state.json"


class Journal:
    def __init__(self, entries: Optional[List[dict]] = None, path: Optional[str] = None) -> None:
        self.entries: List[dict] = list(entries or [])
        self.path = path

    def add(self, entry: dict) -> None:
        entry = dict(entry)
        entry.setdefault("ts", time.time())
        self.entries.append(entry)

    def __len__(self) -> int:
        return len(self.entries)

    def to_json(self) -> str:
        return json.dumps({"version": 1, "entries": self.entries}, indent=2)

    def save(self, path: Optional[str] = None) -> bool:
        target = path or self.path
        if not target:
            return False
        try:
            parent = os.path.dirname(target)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(target, "w") as fh:
                fh.write(self.to_json())
        except OSError:
            return False
        self.path = target
        return True

    @classmethod
    def load(cls, path: str) -> "Journal":
        try:
            with open(path, "r") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return cls(path=path)
        entries = data.get("entries") or []
        return cls(entries=entries, path=path)
