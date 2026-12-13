import json
import unittest
from datetime import datetime
from uuid import UUID

from pmflow.hook_event import CAPABILITIES, event_envelope, normalize
from pmflow.task_policy import HOOK_CLIENTS


class HookEventTest(unittest.TestCase):
    def test_edit_projects_only_verified_metadata(self):
        native = {
            "hook_event_name": "PreToolUse", "session_id": "thread-1", "turn_id": "turn-2",
            "agent_id": "worker-3", "parent_agent_id": "worker-2", "pid": 1701,
            "client_version": "0.177.3", "cwd": "/work", "tool_name": "apply_patch",
            "transcript_path": "/logs/rollout.jsonl", "tool_input": {"command": "private command"},
            "tool_response": {"stdout": "private output"}, "prompt": "private prompt",
            "native": {"event": "private data"}, "_native_event": "private override",
        }
        payload = normalize("codex", native)
        self.assertEqual(payload["tool_input"], native["tool_input"])
        self.assertEqual(native["_native_event"], "private override")
        targets = ("src/file", "/tmp/external", "link/../dst")
        event = event_envelope("codex", payload, targets=targets)
        self.assertNotIn("private", json.dumps(event))
        self.assertEqual(UUID(event["id"]).version, 4)
        self.assertNotEqual(event_envelope("codex", payload)["id"], event["id"])
        self.assertTrue(event["ts"].endswith("Z"))
        datetime.fromisoformat(event["ts"])
        self.assertEqual(event, {
            "v": 1, "id": event["id"], "ts": event["ts"], "client": "codex", "client_version": "0.177.3",
            "source": "hook", "kind": "tool.pre", "cwd": "/work", "native": {"event": "PreToolUse"},
            "session": {"native_id": "thread-1", "execution_id": "worker-3", "parent_id": "worker-2",
                        "prompt_id": "turn-2", "pid": 1701},
            "tool": {"name": "apply_patch", "targets": ["/work/src/file", "/tmp/external", "/work/link/../dst"]},
            "transcript": {"format": "codex-rollout-v1", "path": "/logs/rollout.jsonl"},
        })

    def test_session_end_is_distinct_from_stop(self):
        for client in ("claude", "codex", "qwen", "copilot", "gemini", "pi", "omp"):
            with self.subTest(client=client):
                for event, kind in (("SessionEnd", "session.end"), ("Stop", "turn.stop")):
                    payload = normalize(client, {"hook_event_name": event, "cwd": "/work", "session_id": "s"})
                    self.assertEqual(payload["hook_event_name"], event)
                    envelope = event_envelope(client, payload)
                    self.assertEqual(envelope["kind"], kind)
                    self.assertEqual(envelope["session"]["execution_id"], "s")
                    self.assertIsNone(envelope["session"]["parent_id"])
                    self.assertNotIn("tool", envelope)

    def test_native_aliases_retain_original_event(self):
        cases = (
            ("gemini", "BeforeAgent", "prompt.submit"), ("gemini", "AfterAgent", "turn.stop"),
            ("gemini", "BeforeTool", "tool.pre"), ("gemini", "AfterTool", "tool.post"),
            ("gemini", "PreCompress", "compact.pre"), ("cursor", "sessionStart", "session.start"),
            ("cursor", "sessionEnd", "session.end"), ("pi", "session_shutdown", "session.end"),
            ("omp", "session_shutdown", "session.end"), ("grok", "session_end", "session.end"),
            ("copilot", "subagentStart", "subagent.start"), ("copilot", "subagentStop", "subagent.stop"),
        )
        for client, alias, kind in cases:
            with self.subTest(client=client, alias=alias):
                event = {"hook_event_name": alias, "cwd": "/work", "session_id": "s", "tool_name": "write_file"}
                if client == "cursor":
                    event = {"hook_event_name": alias, "workspace_roots": ["/work"], "conversation_id": "s"}
                elif client == "grok":
                    event = {"hookEventName": alias, "workspaceRoot": "/work", "sessionId": "s"}
                elif client == "copilot":
                    event["subagent_id"] = "worker"
                result = event_envelope(client, normalize(client, event))
                self.assertEqual(result["kind"], kind)
                self.assertEqual(result["native"], {"event": alias})
                self.assertEqual(result["session"]["native_id"], "s")

    def test_agy_uses_conversation_and_tool_call(self):
        event = {
            "hookEventName": "PreToolUse", "conversationId": "a", "rootConversationId": "a",
            "workspacePaths": ["/work"], "transcriptPath": "/work/log.jsonl", "agentId": "unverified",
            "toolCall": {"name": "write_file", "args": {"Path": "file", "Content": "private text"}},
        }
        payload = normalize("agy", event)
        self.assertEqual(payload["tool_input"]["Path"], "file")
        envelope = event_envelope("agy", payload, targets=("file",))
        self.assertEqual(envelope["session"]["execution_id"], "a")
        self.assertEqual(envelope["transcript"]["path"], "/work/log.jsonl")
        self.assertNotIn("private", json.dumps(envelope))
        self.assertIsNone(event_envelope("agy", normalize("agy", {**event, "rootConversationId": "other"})))

    def test_invalid_or_ambiguous_events_are_not_projected(self):
        base = {"hook_event_name": "PreToolUse", "session_id": "s", "cwd": "/work", "tool_name": "write"}
        for key, value in (
            ("session_id", []), ("session_id", ""), ("agent_id", "../other"), ("parent_agent_id", False),
            ("parent_unknown", True), ("is_subagent", True), ("hook_event_name", "milestone.push"),
            ("hook_event_name", []), ("hook_event_name", "SubagentStart"), ("tool_name", "shell --private"),
            ("tool_name", None), ("cwd", "relative"), ("cwd", "/bad\x00path"),
            ("client_version", "free text"), ("pid", True), ("pid", -1), ("prompt_id", {}),
        ):
            with self.subTest(key=key, value=value):
                self.assertIsNone(event_envelope("codex", normalize("codex", {**base, key: value})))
        self.assertIsNone(event_envelope("other", base))
        self.assertIsNone(event_envelope("codex", {**base, "_native_event": "Stop"}))
        for targets in (("",), (None,), ("bad\x00file",), "not-a-tuple"):
            self.assertIsNone(event_envelope("codex", base, targets=targets))

    def test_invalid_transcript_paths_do_not_hide_a_checkpoint(self):
        for path in ("private text", "../file", "/bad\x00file", [], None):
            payload = {"hook_event_name": "Stop", "session_id": "s", "cwd": "/work", "transcript_path": path}
            event = event_envelope("codex", payload)
            self.assertEqual(event["kind"], "turn.stop")
            self.assertNotIn("transcript", event)

    def test_capabilities_are_explicit_per_client(self):
        self.assertEqual(set(CAPABILITIES), set(HOOK_CLIENTS))
        for capabilities in CAPABILITIES.values():
            self.assertEqual(set(capabilities), {
                "session_end", "pre_tool_block", "tool_post", "subagent_ids", "transcript_reader",
                "headless_backend", "context_injection",
            })
            self.assertTrue(all(isinstance(value, bool) for value in capabilities.values()))
        self.assertFalse(CAPABILITIES["opencode"]["session_end"])
        self.assertFalse(CAPABILITIES["agy"]["subagent_ids"])
        self.assertFalse(CAPABILITIES["gemini"]["subagent_ids"])
        self.assertTrue(CAPABILITIES["claude"]["transcript_reader"])
