"""Tests for the shared hook guard and the opt-in native payload capture."""

import io
import json
import os
import stat
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from pmflow import hookguard


class HeadlessTest(unittest.TestCase):
    def assert_headless(self, expected, **env):
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertIs(hookguard.headless(), expected)

    def test_nothing_set(self):
        self.assert_headless(False)

    def test_empty_and_zero_do_not_count(self):
        for value in ("", "0"):
            with self.subTest(value=value):
                self.assert_headless(False, PM_HEADLESS=value)

    def test_each_guard_variable_counts_when_set(self):
        for var in hookguard.HEADLESS_VARS:
            with self.subTest(var=var):
                self.assert_headless(True, **{var: "1"})

    def test_depth(self):
        self.assert_headless(True, PM_DEPTH="1")
        self.assert_headless(True, PM_DEPTH="2")
        self.assert_headless(False, PM_DEPTH="0")
        self.assert_headless(False, PM_DEPTH="")
        self.assert_headless(False, PM_DEPTH="x")

    def test_depth_wins_over_a_zero_guard_value(self):
        self.assert_headless(True, PM_HEADLESS="0", PM_DEPTH="1")


class CaptureTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.directory = self.root / "captures"

    def run_capture(self, payload, directory=None, *, client="claude", entry="task-tracking"):
        env = {} if directory is None else {"PM_HOOK_CAPTURE_DIR": str(directory)}
        with mock.patch.dict(os.environ, env, clear=True):
            hookguard.capture(client, payload, entry=entry)

    def written(self):
        files = sorted(self.directory.iterdir())
        self.assertEqual(len(files), 1)
        return json.loads(files[0].read_text()), files[0]

    def test_unset_variable_writes_nothing(self):
        self.run_capture({"hook_event_name": "SessionStart"})
        self.assertFalse(self.directory.exists())

    def test_relative_directory_writes_nothing(self):
        previous = os.getcwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(self.root)
        self.run_capture({"hook_event_name": "SessionStart"}, "relative-captures")
        self.assertFalse((self.root / "relative-captures").exists())

    def test_absolute_directory_is_created_private_with_one_private_file(self):
        self.run_capture({"hook_event_name": "PreToolUse", "session_id": "s1"}, self.directory)
        self.assertEqual(stat.S_IMODE(self.directory.stat().st_mode), 0o700)
        record, path = self.written()
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertRegex(path.name, r"^claude-task-tracking-PreToolUse-\d+-\d+\.json$")
        self.assertEqual(record["client"], "claude")
        self.assertEqual(record["entry"], "task-tracking")
        self.assertRegex(record["captured_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(record["payload"], {"hook_event_name": "PreToolUse", "session_id": "s1"})

    def test_redaction_keeps_identifiers_and_paths(self):
        payload = {
            "hook_event_name": "PreToolUse",
            "session_id": "session-1",
            "cwd": "/work/repo",
            "tool_name": "Write",
            "transcript_path": "/work/transcript.jsonl",
            "workspace_roots": ["/work/a", "/work/b"],
            "tool_input": {
                "file_path": "/work/repo/a.py",
                "command": "rm -rf /",
                "content": "private content",
                "edits": [{"old_string": "old private", "new_string": "new private"}],
            },
            "tool_response": {"stdout": "private output"},
            "last_assistant_message": "private answer",
            "prompt": "private prompt",
        }
        self.run_capture(payload, self.directory)
        record, _ = self.written()
        kept = record["payload"]
        self.assertEqual(kept["hook_event_name"], "PreToolUse")
        self.assertEqual(kept["session_id"], "session-1")
        self.assertEqual(kept["cwd"], "/work/repo")
        self.assertEqual(kept["tool_name"], "Write")
        self.assertEqual(kept["transcript_path"], "/work/transcript.jsonl")
        self.assertEqual(kept["workspace_roots"], ["/work/a", "/work/b"])
        self.assertEqual(kept["tool_input"]["file_path"], "/work/repo/a.py")
        self.assertEqual(kept["prompt"], "<redacted 14 chars>")
        self.assertEqual(kept["last_assistant_message"], "<redacted 14 chars>")
        self.assertEqual(kept["tool_input"]["command"], "<redacted 8 chars>")
        self.assertEqual(kept["tool_input"]["content"], "<redacted 15 chars>")
        self.assertEqual(kept["tool_response"]["stdout"], "<redacted 14 chars>")
        self.assertEqual(kept["tool_input"]["edits"], [
            {"old_string": "<redacted 11 chars>", "new_string": "<redacted 11 chars>"},
        ])

    def test_long_allowlisted_string_is_redacted(self):
        self.run_capture({"cwd": "x" * 257, "session_id": "s" * 256}, self.directory)
        record, _ = self.written()
        self.assertEqual(record["payload"]["cwd"], "<redacted 257 chars>")
        self.assertEqual(record["payload"]["session_id"], "s" * 256)

    def test_numbers_booleans_and_null_are_kept(self):
        payload = {"hook_event_name": "Stop", "count": 3, "ok": True, "missing": None,
                   "ratio": 0.5, "items": [1, 2]}
        self.run_capture(payload, self.directory)
        record, _ = self.written()
        self.assertEqual(record["payload"], payload)

    def test_existing_regular_file_neither_raises_nor_prints(self):
        target = self.root / "captures-file"
        target.write_text("unchanged")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), mock.patch.dict(
            os.environ, {"PM_HOOK_CAPTURE_DIR": str(target)}, clear=True,
        ):
            hookguard.capture("claude", {"hook_event_name": "SessionStart"}, entry="task-tracking")
        self.assertEqual(target.read_text(), "unchanged")
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))

    def test_non_dict_payload_writes_nothing(self):
        self.run_capture(["not", "a", "dict"], self.directory)
        self.assertFalse(self.directory.exists())


if __name__ == "__main__":
    unittest.main()
