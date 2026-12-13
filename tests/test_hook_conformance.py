"""Replay sanitized native events against the task gate in an isolated checkout."""

import json
import unittest

import test_task_hooks
from test_hook_fixtures import FIXTURES, TOOLS

from pmflow import hook_event
from pmflow.task_store import Execution

KINDS = {
    "SessionStart": "session.start", "SessionEnd": "session.end",
    "UserPromptSubmit": "prompt.submit", "BeforeAgent": "prompt.submit", "PreInvocation": "prompt.submit",
    "PreToolUse": "tool.pre", "BeforeTool": "tool.pre", "PostToolUse": "tool.post", "AfterTool": "tool.post",
    "Stop": "turn.stop", "AfterAgent": "turn.stop",
}


def captures(client):
    return [row["payload"] for row in json.loads((FIXTURES / f"{client}.json").read_text())]


class HookConformanceTest(unittest.TestCase):
    def setUp(self):
        self.gate = test_task_hooks.TaskHooksTest()
        self.addCleanup(self.gate.doCleanups)
        self.gate.setUp()

    def replay(self, client, payload, decision, route):
        path = self.gate.data / f"task-hook-{client}.json"
        path.unlink(missing_ok=True)
        result = self.gate.run_raw(client, {**payload, "cwd": str(self.gate.repo)}, hook=test_task_hooks.DISPATCHER)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.gate.data / "claims").exists())
        self.assertFalse((self.gate.data / "queue").exists())
        response = json.loads(result.stdout)
        heartbeat = json.loads(path.read_text())
        self.assertEqual((heartbeat["decision"], heartbeat["route"]), (decision, route))
        for private in ("<redacted", "fixture-private-instructions"):
            self.assertNotIn(private, json.dumps([response, heartbeat]))
        return response

    def test_canonical_kind_and_identity_for_every_capture(self):
        for client in TOOLS:
            for native in captures(client):
                name = native.get("hook_event_name") or native["hookEventName"]
                with self.subTest(client=client, event=name):
                    event = hook_event.event_envelope(client, hook_event.normalize(client, native))
                    self.assertEqual(event["kind"], KINDS[name])
                    self.assertEqual(event["native"], {"event": name})
                    self.assertEqual(event["session"]["native_id"], native.get("session_id") or native["conversationId"])
                    self.assertNotIn("<redacted", json.dumps(event))

    def test_captured_edits_require_a_binding_and_accept_it(self):
        for client, tools in TOOLS.items():
            edits = {}
            for native in captures(client):
                event = hook_event.normalize(client, native)
                if event["hook_event_name"] != "PreToolUse" or event["tool_name"] == "Bash":
                    continue
                tool = event["tool_name"]
                args = native["toolCall"]["args"] if client == "agy" else native["tool_input"]
                self.assertEqual(event["tool_input"], args)
                if tool == "apply_patch":
                    # The capture strips command contents. Supply a harmless native patch for target validation.
                    args["command"] = "*** Begin Patch\n*** Add File: sample.txt\n+ok\n*** End Patch"
                for field in ("file_path", "path", "Path"):
                    if args.get(field) == "/workspace/sample.txt":
                        args[field] = str(self.gate.repo / "sample.txt")
                edits[tool] = native
                with self.subTest(client=client, tool=tool, bound=False):
                    denied = self.replay(client, native, "blocked", "native_edit")
                    if client in {"claude", "codex", "qwen"}:
                        denied = denied["hookSpecificOutput"]
                    if client in {"claude", "codex", "qwen", "copilot"}:
                        self.assertEqual(denied["permissionDecision"], "deny")
                    else:
                        self.assertEqual(denied["decision"], "deny" if client in {"agy", "gemini"} else "blocked")

            self.assertEqual(set(edits), tools - {"Bash"})
            session = hook_event.normalize(client, next(iter(edits.values())))["session_id"]
            key = self.gate.store.capture(
                **self.gate.context.store_args(), origin=self.gate.context.origin, project="fixture",
                title=f"Check {client}", next_step="Read back", execution=Execution(client, session, session),
            )["task_key"]
            for tool, native in edits.items():
                with self.subTest(client=client, tool=tool, bound=True):
                    allowed = self.replay(client, native, "allow", "native_edit")
                    if client in {"omp", "opencode", "pi"}:
                        self.assertEqual(allowed, {"decision": "allow", "route": "native_edit", "task_key": key})
                    else:
                        self.assertEqual(allowed, {"decision": "ask"} if client == "agy" else {})

    def test_codex_shell_is_opaque_and_redacted_patch_cannot_authorize_a_target(self):
        edits = {p["tool_name"]: p for p in captures("codex") if p["hook_event_name"] == "PreToolUse"}
        self.assertEqual(self.replay("codex", edits["Bash"], "observe", "opaque"), {})
        patch = edits["apply_patch"]
        session = patch["session_id"]
        self.gate.store.resume(self.gate.capture("codex"), execution=Execution("codex", session, session),
                               **self.gate.context.store_args())
        denied = self.replay("codex", patch, "blocked", "native_edit")
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_copilot_prompt_injects_task_context(self):
        native = next(p for p in captures("copilot") if p["hook_event_name"] == "UserPromptSubmit")
        native["prompt"] = "fixture-private-instructions"
        context = self.replay("copilot", native, "observe", "unbound")["additionalContext"]
        self.assertIn(f"--client copilot --session {native['session_id']}", context)

    def test_codex_missing_parent_requires_a_single_task_in_the_session(self):
        first = self.gate.capture("codex")
        launch = {"session_id": "fixture-session", "hook_event_name": "SubagentStart"}

        def binding(agent):
            execution = Execution("codex", "fixture-session", agent)
            return self.gate.store.hook_state(self.gate.context.destination, execution)[1]

        for agent in ("child", "sibling"):
            self.replay("codex", {**launch, "agent_id": agent}, "observe", "worker_launch")
            worker = binding(agent)
            self.assertEqual((worker["task_key"], worker["frozen"]), (first, 1))

        second = self.gate.capture("codex", "New objective")
        self.replay("codex", {**launch, "agent_id": "nested"}, "observe", "worker_unbound")
        self.assertIsNone(binding("nested"))
        for agent, parent, expected in (("nested", "child", first), ("new-child", "fixture-session", second)):
            self.replay("codex", {**launch, "agent_id": agent, "parent_agent_id": parent},
                        "observe", "worker_launch")
            worker = binding(agent)
            self.assertEqual((worker["task_key"], worker["frozen"]), (expected, 1))

    def test_codex_missing_parent_considers_explicitly_resumed_workers(self):
        first = self.gate.capture("codex")
        worker = Execution("codex", "fixture-session", "worker")
        self.gate.store.resume(first, execution=worker, **self.gate.context.store_args())
        destination = self.gate.context.destination
        _, binding = self.gate.store.hook_state(destination, worker)
        self.assertEqual((binding["task_key"], binding["frozen"]), (first, 0))
        self.gate.capture("codex", "New objective")

        launch = {"session_id": "fixture-session", "hook_event_name": "SubagentStart", "agent_id": "nested"}
        nested = Execution("codex", "fixture-session", "nested")
        self.replay("codex", launch, "observe", "worker_unbound")
        self.assertIsNone(self.gate.store.hook_state(destination, nested)[1])
        self.replay("codex", {**launch, "parent_agent_id": "worker"}, "observe", "worker_launch")
        _, binding = self.gate.store.hook_state(destination, nested)
        self.assertEqual((binding["task_key"], binding["frozen"]), (first, 1))

    def test_nested_worker_inherits_the_immediate_parents_original_task(self):
        for client in ("codex", "copilot", "omp"):
            with self.subTest(client=client):
                first = self.gate.capture(client, f"Original {client}")
                launch = {"session_id": "fixture-session", "hook_event_name": "SubagentStart"}
                self.replay(client, {**launch, "agent_id": "child", "parent_agent_id": "fixture-session"},
                            "observe", "worker_launch")
                self.gate.capture(client, f"New objective {client}")
                self.replay(client, {**launch, "agent_id": "grandchild", "parent_agent_id": "child"},
                            "observe", "worker_launch")
                _, binding = self.gate.store.hook_state(
                    self.gate.context.destination, Execution(client, "fixture-session", "grandchild"),
                )
                self.assertEqual((binding["task_key"], binding["frozen"]), (first, 1))
                self.replay(client, {**launch, "agent_id": "orphan", "parent_unknown": True},
                            "observe", "worker_unbound")
                _, orphan = self.gate.store.hook_state(
                    self.gate.context.destination, Execution(client, "fixture-session", "orphan"),
                )
                self.assertIsNone(orphan)
