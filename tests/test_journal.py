"""The undo journal must survive crashes and must never fail silently."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from unlockctl import cli
from unlockctl.state import Journal, JournalError
from tests.test_endtoend import FAKE_MACHINE
from tests.helpers import make_tree


class AtomicSaveTest(unittest.TestCase):
    def test_save_and_load_round_trip(self) -> None:
        path = os.path.join(tempfile.mkdtemp(), "sub", "state.json")
        journal = Journal(entries=[{"type": "file", "path": "/x", "old": "1", "new": "2"}])
        self.assertTrue(journal.save(path))
        self.assertEqual(Journal.load(path).entries[0]["path"], "/x")

    def test_no_temp_files_are_left_behind(self) -> None:
        directory = tempfile.mkdtemp()
        Journal(entries=[{"type": "file"}]).save(os.path.join(directory, "state.json"))
        self.assertEqual(os.listdir(directory), ["state.json"])

    def test_failed_write_keeps_the_old_journal(self) -> None:
        directory = tempfile.mkdtemp()
        path = os.path.join(directory, "state.json")
        Journal(entries=[{"type": "file", "path": "/old"}]).save(path)

        new = Journal(entries=[{"type": "file", "path": "/new"}])
        with mock.patch("unlockctl.state.os.replace", side_effect=OSError("disk gone")):
            self.assertFalse(new.save(path))
        self.assertIn("disk gone", new.error)
        self.assertEqual(Journal.load(path).entries[0]["path"], "/old")
        self.assertEqual(os.listdir(directory), ["state.json"])

    def test_unwritable_directory_reports_an_error(self) -> None:
        blocker = os.path.join(tempfile.mkdtemp(), "file")
        with open(blocker, "w") as fh:
            fh.write("x")
        journal = Journal(entries=[{"type": "file"}])
        self.assertFalse(journal.save(os.path.join(blocker, "state.json")))
        self.assertTrue(journal.error)


class StrictLoadTest(unittest.TestCase):
    def _write(self, text: str) -> str:
        path = os.path.join(tempfile.mkdtemp(), "state.json")
        with open(path, "w") as fh:
            fh.write(text)
        return path

    def test_missing_file_is_an_empty_journal(self) -> None:
        path = os.path.join(tempfile.mkdtemp(), "state.json")
        self.assertEqual(len(Journal.load(path)), 0)

    def test_truncated_file_raises(self) -> None:
        with self.assertRaises(JournalError):
            Journal.load(self._write('{"version": 1, "entries": [{"type": "fi'))

    def test_wrong_shape_raises(self) -> None:
        for text in ("[]", '{"entries": "nope"}', '{"entries": [1, 2]}', "null"):
            with self.assertRaises(JournalError, msg=text):
                Journal.load(self._write(text))


class CliJournalTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tempfile.mkdtemp()
        make_tree(self.root, FAKE_MACHINE)

    def _run(self, state_dir: str, *args: str):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--root", self.root, "--state-dir", state_dir] + list(args))
        return code, out.getvalue(), err.getvalue()

    def test_unlock_fails_loudly_when_the_journal_cannot_be_saved(self) -> None:
        # the state directory exists, but state.json cannot be replaced
        state = tempfile.mkdtemp()
        os.mkdir(os.path.join(state, "state.json"))
        code, out, err = self._run(state, "unlock", "--profile", "gaming")
        self.assertEqual(code, cli.EXIT_ERROR)
        self.assertIn("undo journal could not be written", err)
        self.assertIn("NOT be able to undo", err)
        # the record printed for manual undo must be valid JSON
        record = err[err.index("{"):]
        self.assertTrue(json.loads(record)["entries"])

    def test_unlock_succeeds_and_records_when_the_journal_can_be_saved(self) -> None:
        state = tempfile.mkdtemp()
        code, out, err = self._run(state, "unlock", "--profile", "gaming")
        self.assertEqual(code, cli.EXIT_OK, out + err)
        self.assertIn("recorded in", out)
        self.assertEqual(err, "")

    def test_restore_refuses_a_damaged_journal_and_keeps_it(self) -> None:
        state = tempfile.mkdtemp()
        path = os.path.join(state, "state.json")
        with open(path, "w") as fh:
            fh.write('{"version": 1, "entries": [')
        code, out, err = self._run(state, "restore")
        self.assertEqual(code, cli.EXIT_ERROR)
        self.assertIn("cannot read journal", err)
        self.assertNotIn("nothing to restore", out)
        self.assertTrue(os.path.exists(path))


if __name__ == "__main__":
    unittest.main()
