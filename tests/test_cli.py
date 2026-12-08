"""Tests for the CLI and the restore path."""

from __future__ import annotations

import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout

from unlockctl import cli, restore
from unlockctl.state import Journal
from tests.helpers import make_ctx, make_tree, path_in


class RestoreTest(unittest.TestCase):
    def test_file_entry_is_restored(self) -> None:
        tmp = tempfile.mkdtemp()
        path = "/sys/test/value"
        make_tree(tmp, {path: "99\n"})
        ctx = make_ctx(root=tmp)
        ctx.record({"type": "file", "path": path, "old": "42", "new": "99"})

        journal_path = os.path.join(tmp, "state.json")
        self.assertTrue(ctx.journal.save(journal_path))
        journal = Journal.load(journal_path)
        self.assertEqual(len(journal), 1)

        count = restore.restore(ctx, journal)
        self.assertEqual(count, 1)
        with open(path_in(tmp, path)) as fh:
            self.assertEqual(fh.read().strip(), "42")

    def test_entries_are_replayed_in_reverse(self) -> None:
        tmp = tempfile.mkdtemp()
        make_tree(tmp, {"/sys/test/a": "1\n", "/sys/test/b": "2\n"})
        ctx = make_ctx(root=tmp)
        for name in ("a", "b"):
            ctx.record({"type": "file", "path": "/sys/test/" + name, "old": "0", "new": "1"})

        journal = Journal(entries=ctx.journal.entries)
        order = []
        original = restore.HANDLERS["file"]

        def spy(context, entry):
            order.append(entry["path"])
            return original(context, entry)

        restore.HANDLERS["file"] = spy
        try:
            restore.restore(ctx, journal)
        finally:
            restore.HANDLERS["file"] = original

        self.assertEqual(order, ["/sys/test/b", "/sys/test/a"])


class CliTest(unittest.TestCase):
    def test_status_prints_something(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(["--root", "/", "status"])
        self.assertEqual(code, 0)
        self.assertIn("CPU", buf.getvalue())

    def test_profiles_listing(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(["profiles"])
        self.assertEqual(code, 0)
        self.assertIn("gaming", buf.getvalue())

    def test_unknown_profile_is_rejected(self) -> None:
        with self.assertRaises(SystemExit):
            cli.main(["unlock", "--profile", "nope"])

    def test_dry_run_does_not_touch_anything(self) -> None:
        tmp = tempfile.mkdtemp()
        make_tree(
            tmp,
            {
                "/sys/class/powercap/intel-rapl:0/name": "package\n",
                "/sys/class/powercap/intel-rapl:0/constraint_0_name": "long_term\n",
                "/sys/class/powercap/intel-rapl:0/constraint_0_power_limit_uw": "28000000\n",
                "/sys/class/powercap/intel-rapl:0/constraint_0_max_power_uw": "65000000\n",
            },
        )
        buf = io.StringIO()
        with redirect_stdout(buf):
            cli.main(["--root", tmp, "--dry-run", "unlock", "--profile", "gaming"])
        with open(
            path_in(tmp, "/sys/class/powercap/intel-rapl:0/constraint_0_power_limit_uw")
        ) as fh:
            self.assertEqual(int(fh.read().strip()), 28000000)


if __name__ == "__main__":
    unittest.main()
