import json
import re
import unittest
from pathlib import Path

from pmflow import hookguard

FIXTURES = Path(__file__).parent / "fixtures" / "hook-events"
TOOLS = {
    "agy": {"write_file", "edit_file"},
    "claude": {"Write"},
    "codex": {"apply_patch", "Bash"},
    "copilot": {"Edit"},
    "gemini": {"write_file", "replace"},
    "omp": {"write", "edit"},
    "opencode": {"write"},
    "pi": {"edit"},
    "qwen": {"write_file", "edit"},
}
ENUM_VALUES = set().union(*TOOLS.values()) | {
    "SessionStart", "SessionEnd", "PreInvocation", "PreToolUse", "PostToolUse", "Stop", "UserPromptSubmit",
    "BeforeAgent", "BeforeTool", "AfterAgent", "AfterTool", "NO_TOOL_CALL", "main", "pm-local",
    "complete", "exit", "other", "new", "prompt", "startup", "acceptEdits", "auto-edit", "auto_edit",
    "bypassPermissions", "agent_end", "array", "before_agent_start", "json_schema", "object",
    "session.execution.succeeded", "session_start", "string", "text", "thinking", "tool-call", "tool-result",
    "toolCall", "tool_call",
}


class HookFixtureTest(unittest.TestCase):
    def test_native_captures(self):
        self.assertEqual({p.name for p in FIXTURES.iterdir()}, {f"{client}.json" for client in TOOLS})
        for client, expected in TOOLS.items():
            with self.subTest(client=client):
                tools = set()
                events = set()
                for record in json.loads((FIXTURES / f"{client}.json").read_text()):
                    self.assertEqual(set(record), {"client", "entry", "payload"})
                    self.assertEqual(record["client"], client)
                    self.assertIn(record["entry"], {"task-tracking", "pm-hook"})
                    payload = record["payload"]
                    self.assertEqual(payload["cwd"], "/workspace")
                    self.assertTrue(payload.get("session_id") or payload.get("conversationId"))
                    event = payload.get("hook_event_name") or payload["hookEventName"]
                    events.add(event)
                    if event in {"PreToolUse", "BeforeTool"}:
                        tools.add(payload.get("tool_name") or payload["toolCall"]["name"])
                self.assertEqual(tools, expected)
                if client in {"codex", "copilot", "gemini"}:
                    self.assertIn("SessionEnd", events)

    def test_no_private_paths_live_identifiers_or_free_text(self):
        for path in FIXTURES.glob("*.json"):
            with self.subTest(client=path.stem):
                for record in json.loads(path.read_text()):
                    self.check_payload(record["payload"])

    def test_rejects_unsanitized_data(self):
        for example in (
            {"session_id": 123}, {"cwd": False}, {"workspacePaths": [42]}, {"id": {"value": 1}},
            {"properties": {"session_id": 42}}, {"properties": {"path": None}},
            {"timestamp": 1797109205}, {"time": {"updated": 1797109205000}},
            {"tool_response": {"name": "JaneDoe"}}, {"tool_response": {"name": "main"}},
            {"native": {"agent": {"name": "JaneDoe"}}}, {"tool_input": {"path": "/home/user/private.txt"}},
            {"tool_input": {"name": "main"}}, {"arguments": {"nested": {"id": "id-1"}}},
            {"prefix_" + "x" * 20: "<redacted 1 chars>"},
        ):
            with self.subTest(example=example), self.assertRaises(AssertionError):
                self.check_payload(example)

    def check_payload(self, value, key="", parent="", zone=hookguard.ENVELOPE):
        identifier = hookguard._identifier_key(key)
        path = hookguard._path_key(key)
        # Tool schemas declare fields named id and path under properties.
        schema = parent == "properties" and isinstance(value, dict)
        path_list = key in {"workspacePaths", "paths"} and isinstance(value, list)
        if (identifier or path) and not (schema or path_list):
            self.assertIsInstance(value, str)
        if isinstance(value, dict):
            for name, child in value.items():
                self.assertRegex(name, r"^(?:[A-Za-z_][A-Za-z0-9_.-]{0,63}|<redacted key \d+>)$")
                self.assertNotRegex(name, hookguard._LONG_RUN)
                self.check_payload(child, name, key, hookguard._zone(name, zone))
        elif isinstance(value, list):
            for child in value:
                if path_list:
                    self.assertIsInstance(child, str)
                self.check_payload(child, key, parent, zone)
        elif type(value) in (int, float):
            # Counts and relative times stay small. Reject epoch seconds and milliseconds.
            self.assertTrue(0 <= value <= 12_000)
        elif isinstance(value, str) and not re.fullmatch(r"<redacted \d+ chars>", value):
            self.assertNotEqual(zone, hookguard.OUTPUT)
            if zone == hookguard.INPUT:
                self.assertTrue(path)
            if identifier:
                self.assertRegex(value, r"^id-\d{1,2}$")
            elif path:
                self.assertIn(value, {"/workspace", "/workspace/sample.txt", "sample.txt", "/transcripts/session.jsonl"})
            else:
                self.assertIn(key, hookguard._ENUM_KEYS)
                self.assertIn(value, ENUM_VALUES)
