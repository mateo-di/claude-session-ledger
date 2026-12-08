"""Tests for the shared hook guard and the opt-in native payload capture."""

import hashlib
import hmac
import io
import json
import os
import re
import stat
import tempfile
import threading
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
        files = sorted(self.directory.glob("*.json"))
        self.assertEqual(len(files), 1)
        return json.loads(files[0].read_text()), files[0]

    def pseudo(self, value, directory=None):
        salt = ((directory or self.directory) / ".salt").read_bytes()
        return "id-" + hmac.new(salt, value.encode(), hashlib.sha256).hexdigest()[:12]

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
        self.assertEqual(
            record["payload"],
            {"hook_event_name": "PreToolUse", "session_id": self.pseudo("s1")},
        )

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
        self.assertEqual(kept["session_id"], self.pseudo("session-1"))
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
        # An identifier becomes its pseudonym whatever its length.
        self.assertEqual(record["payload"]["session_id"], self.pseudo("s" * 256))

    def test_input_subtree_keeps_only_paths(self):
        payload = {
            "tool_input": {
                "name": "Alice Smith salary 90k", "reason": "free text", "id": "abc123",
                "file_path": "/work/a.py", "path": "/work/b.py",
                "paths": ["/work/c.py", "/work/d.py"],
            },
            "args": {"Path": "/work/e.py"},
        }
        self.run_capture(payload, self.directory)
        record, _ = self.written()
        kept = record["payload"]
        for key in ("name", "reason", "id"):
            with self.subTest(key=key):
                self.assertRegex(kept["tool_input"][key], r"^<redacted \d+ chars>$")
        self.assertEqual(kept["tool_input"]["file_path"], "/work/a.py")
        self.assertEqual(kept["tool_input"]["path"], "/work/b.py")
        self.assertEqual(kept["tool_input"]["paths"], ["/work/c.py", "/work/d.py"])
        self.assertEqual(kept["args"]["Path"], "/work/e.py")

    def test_output_subtree_redacts_every_string(self):
        payload = {
            "tool_response": {"status": "ok", "filePath": "/work/a.py"},
            "result": {"items": [{"name": "Alice Smith"}]},
        }
        self.run_capture(payload, self.directory)
        record, _ = self.written()
        kept = record["payload"]
        self.assertRegex(kept["tool_response"]["status"], r"^<redacted \d+ chars>$")
        self.assertRegex(kept["tool_response"]["filePath"], r"^<redacted \d+ chars>$")
        self.assertRegex(kept["result"]["items"][0]["name"], r"^<redacted \d+ chars>$")

    def test_envelope_keeps_only_identifier_like_tokens(self):
        uuid = "123e4567-e89b-12d3-a456-426614174000"
        self.run_capture({"hook_event_name": "Stop", "reason": "exit", "session_id": uuid}, self.directory)
        record, _ = self.written()
        self.assertEqual(
            record["payload"],
            {"hook_event_name": "Stop", "reason": "exit",
             "session_id": self.pseudo(uuid)},
        )

        self.directory = self.root / "captures-2"
        self.run_capture({"reason": "free text with spaces"}, self.directory)
        record, _ = self.written()
        self.assertRegex(record["payload"]["reason"], r"^<redacted \d+ chars>$")

    def test_unsafe_dict_keys_are_redacted_by_position(self):
        self.run_capture({"env": {"TOKEN=abc": "x", "HOME": "/h"}}, self.directory)
        record, path = self.written()
        self.assertEqual(list(record["payload"]["env"]), ["<redacted key 0>", "HOME"])
        text = path.read_text()
        self.assertNotIn("TOKEN=abc", text)
        self.assertNotIn("x", text)

    def test_deeply_nested_payload_neither_raises_nor_writes(self):
        payload: dict = {"hook_event_name": "Stop"}
        for _ in range(5000):
            payload = {"nested": payload}
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.run_capture(payload, self.directory)
        self.assertEqual(list(self.directory.glob("*.json")), [])
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))

    def test_lone_surrogate_is_written_as_escaped_json(self):
        self.run_capture({"hook_event_name": "X", "cwd": "\ud800"}, self.directory)
        record, _ = self.written()
        self.assertEqual(record["payload"], {"hook_event_name": "X", "cwd": "<redacted 1 chars>"})

    def test_identifier_keys_are_pseudonymized_not_kept(self):
        self.run_capture(
            {"id": "ghp_abcdefghijklmnopqrstuvwxyz0123456789", "name": "sk-abcdefghijklmnopqrstuvwxyz",
             "user_id": "alice@example.com", "status": "hunter2"},
            self.directory,
        )
        kept = self.written()[0]["payload"]
        self.assertEqual(kept["id"], self.pseudo("ghp_abcdefghijklmnopqrstuvwxyz0123456789"))
        self.assertEqual(kept["user_id"], self.pseudo("alice@example.com"))
        self.assertEqual(kept["status"], "<redacted 7 chars>")
        self.assertEqual(kept["name"], "<redacted 29 chars>")

    def test_input_subtree_redacts_path_shaped_free_text(self):
        self.run_capture({"tool_input": {"path": "password hunter2 is here"}}, self.directory)
        self.assertRegex(self.written()[0]["payload"]["tool_input"]["path"], r"^<redacted \d+ chars>$")

    def test_path_key_suffix_requires_a_real_path(self):
        self.run_capture({"note_path": "free text with spaces"}, self.directory)
        self.assertRegex(self.written()[0]["payload"]["note_path"], r"^<redacted \d+ chars>$")

    def test_path_value_must_contain_a_separator(self):
        self.run_capture({"transcript_path": "sk-live-abcdefghijklmnop"}, self.directory)
        self.assertRegex(self.written()[0]["payload"]["transcript_path"], r"^<redacted \d+ chars>$")

    def test_substring_path_keys_are_not_path_keys(self):
        self.run_capture({"tool_input": {"pathology": "free text here"}}, self.directory)
        self.assertRegex(self.written()[0]["payload"]["tool_input"]["pathology"], r"^<redacted \d+ chars>$")

    def capture_id(self, directory, value):
        with mock.patch.dict(os.environ, {"PM_HOOK_CAPTURE_DIR": str(directory)}, clear=True):
            hookguard.capture("claude", {"session_id": value}, entry="task-tracking")
        return json.loads(sorted(directory.glob("*.json"))[-1].read_text())["payload"]["session_id"]

    def test_pseudonym_correlates_within_one_directory_only(self):
        first = self.capture_id(self.directory, "session-7")
        self.assertEqual(self.capture_id(self.directory, "session-7"), first)
        self.assertNotEqual(self.capture_id(self.directory, "session-8"), first)
        self.assertNotEqual(self.capture_id(self.root / "other", "session-7"), first)

    def test_low_entropy_id_is_not_the_unsalted_hash(self):
        pseudonym = self.capture_id(self.directory, "1234")
        self.assertNotEqual(pseudonym, "id-03ac674216f3")
        self.assertEqual(pseudonym, self.pseudo("1234"))

    def test_salt_is_a_private_regular_file_of_32_bytes(self):
        self.run_capture({"session_id": "s"}, self.directory)
        salt = self.directory / ".salt"
        info = salt.lstat()
        self.assertTrue(stat.S_ISREG(info.st_mode))
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o600)
        self.assertEqual(info.st_size, 32)
        self.assertEqual([p.name for p in self.directory.iterdir() if p.name.startswith(".salt.")], [])

    def test_symlinked_or_short_salt_writes_no_capture(self):
        out, err = io.StringIO(), io.StringIO()
        for kind in ("symlink", "short"):
            with self.subTest(kind=kind):
                directory = self.root / f"captures-{kind}"
                directory.mkdir()
                if kind == "symlink":
                    real = self.root / "real-salt"
                    real.write_bytes(b"x" * 32)
                    (directory / ".salt").symlink_to(real)
                else:
                    (directory / ".salt").write_bytes(b"short")
                with redirect_stdout(out), redirect_stderr(err):
                    self.run_capture({"session_id": "s"}, directory)
                self.assertEqual(list(directory.glob("*.json")), [])
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))

    def test_fifo_salt_does_not_hang_and_writes_no_capture(self):
        self.directory.mkdir()
        os.mkfifo(self.directory / ".salt")
        out, err = io.StringIO(), io.StringIO()
        worker = threading.Thread(target=self.run_capture, args=({"session_id": "s"}, self.directory), daemon=True)
        with redirect_stdout(out), redirect_stderr(err):
            worker.start()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(list(self.directory.glob("*.json")), [])
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))

    def test_group_readable_salt_writes_no_capture(self):
        self.directory.mkdir()
        salt = self.directory / ".salt"
        salt.write_bytes(b"K" * 32)
        salt.chmod(0o644)
        self.run_capture({"session_id": "s"}, self.directory)
        self.assertEqual(list(self.directory.glob("*.json")), [])

    def test_numeric_identifiers_are_pseudonymized(self):
        self.run_capture({"user_id": 1234, "session_id": ["a", 5], "count": 3, "ok": True}, self.directory)
        kept = self.written()[0]["payload"]
        self.assertEqual(kept["user_id"], self.pseudo("1234"))
        self.assertEqual(kept["session_id"], [self.pseudo("a"), self.pseudo("5")])
        self.assertEqual((kept["count"], kept["ok"]), (3, True))

    def test_credential_and_url_shaped_values_are_redacted(self):
        probes = [
            {"cwd": "https://user:token@host/x"},
            {"path": "/home/u/ghp_abcdefghij1234567890/x"},
            {"file_path": "/x?token"},
            {"file_path": "/a#frag"},
            {"paths": ["/a/b@c"]},
            {"reason": "hunter2"},
            {"type": "password123"},
            {"reason": "sk-abc123DEFghi"},
        ]
        for index, payload in enumerate(probes):
            with self.subTest(payload=payload):
                directory = self.root / f"probe-{index}"
                self.run_capture(payload, directory)
                kept = json.loads(next(directory.glob("*.json")).read_text())["payload"]
                text = json.dumps(kept)
                for value in payload.values():
                    for leaked in (value if isinstance(value, list) else [value]):
                        self.assertNotIn(leaked, text)
                self.assertIn("<redacted", text)

    def test_token_like_dict_keys_are_redacted(self):
        self.run_capture({"ghp_abcdefghij1234567890": "v", "tool_input": {"ghp_abcdefghij1234567890": "v"}},
                         self.directory)
        record, path = self.written()
        self.assertNotIn("ghp_", path.read_text())
        self.assertEqual(list(record["payload"])[0], "<redacted key 0>")
        self.assertEqual(list(record["payload"]["tool_input"]), ["<redacted key 0>"])

    def test_home_directory_is_shown_as_tilde(self):
        directory = self.root / "captures-home"
        slug = re.sub(r"[^A-Za-z0-9]", "-", str(self.root))
        with mock.patch.dict(os.environ, {"PM_HOOK_CAPTURE_DIR": str(directory), "HOME": str(self.root)}, clear=True):
            hookguard.capture("claude", {
                "transcript_path": f"{self.root}/repo/transcript.jsonl",
                "agent_transcript_path": f"{self.root}/.claude/projects/{slug}-repo/t.jsonl",
                "tool_input": {"file_path": f"{self.root}/repo/a.py"},
            }, entry="task-tracking")
        files = sorted(directory.glob("*.json"))
        self.assertEqual(len(files), 1)
        kept = json.loads(files[0].read_text())["payload"]
        self.assertEqual(kept["transcript_path"], "~/repo/transcript.jsonl")
        self.assertEqual(kept["agent_transcript_path"], "~/.claude/projects/-~-repo/t.jsonl")
        self.assertEqual(kept["tool_input"]["file_path"], "~/repo/a.py")

    def test_tool_and_event_names_are_kept(self):
        self.run_capture({"hook_event_name": "PreToolUse", "tool_name": "mcp__basic-memory__bm_search"}, self.directory)
        self.assertEqual(
            self.written()[0]["payload"],
            {"hook_event_name": "PreToolUse", "tool_name": "mcp__basic-memory__bm_search"},
        )

    def test_nan_payload_writes_no_file(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.run_capture({"hook_event_name": "Stop", "x": float("nan")}, self.directory)
        self.assertEqual(list(self.directory.glob("*.json")), [])
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))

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
