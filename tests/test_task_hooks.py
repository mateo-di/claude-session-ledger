import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pmflow.task_cli import _hook_observations
from pmflow.task_policy import TaskPolicy
from pmflow.task_store import Execution, TaskStore

HOOK = Path(__file__).resolve().parents[1] / "hooks" / "task-tracking.py"
DISPATCHER = HOOK.parents[1] / "bin" / "pm-hook"


class TaskHooksTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.repo = root / "personal-repo"
        self.personal = root / "personal"
        self.excluded = self.personal / "excluded"
        self.outside = root / "outside"
        self.repo.mkdir()
        self.excluded.mkdir(parents=True)
        self.outside.mkdir()
        self.data = root / "state"
        config = root / "config" / "pm-flow" / "tasks.toml"
        config.parent.mkdir(parents=True)
        self.env = {
            key: value for key, value in os.environ.items()
            if not key.startswith(("GIT_", "PM_TASK_"))
            and key not in ("PM_HEADLESS", "CONFIG_DRIFT_REVIEW_CHILD", "CLAUDE_AUTO_TITLE_INTERNAL",
                            "PM_DEPTH", "PM_HOOK_CAPTURE_DIR")
        }
        self.env.update(PM_FLOW_DATA=str(self.data), XDG_CONFIG_HOME=str(config.parent.parent))
        for args in (("init", "-q"), ("remote", "add", "origin", "https://github.com/example/project")):
            subprocess.run(["git", *args], cwd=self.repo, env=self.env, capture_output=True, check=True, timeout=5)
        config.write_text(
            'destination = "fixture-board"\n'
            f'personal_roots = [{json.dumps(str(self.personal))}]\n'
            f'excluded_roots = [{json.dumps(str(self.excluded))}]\n'
            'categories = ["research"]\n'
            '[[repositories]]\n'
            f'root = {json.dumps(str(self.repo))}\n'
            'remote = "github.com/example/project"\n'
        )
        self.context = TaskPolicy.load(config).context(self.repo)
        self.store = TaskStore(self.data / "tasks.sqlite3")
        self.store.set_modes(destination=self.context.destination, hook_mode="enforce")

    def run_hook(self, client, *, enforce=True, **overrides):
        native_tools = {
            "codex": ("apply_patch", {"command": "*** Begin Patch\n*** Add File: safe.txt\n+ok\n*** End Patch"}),
            "claude": ("Write", {"file_path": "safe.txt"}),
            "opencode": ("write", {"filePath": "safe.txt"}),
        }
        tool, inputs = native_tools[client]
        payload = {"hook_event_name": "PreToolUse", "cwd": str(self.repo), "session_id": "fixture-session",
                   "tool_name": tool, "tool_input": inputs, **overrides}
        return self.run_payload(client, payload, enforce=enforce)

    def run_raw(self, client, payload, *, enforce=True, env=None, hook=HOOK):
        argv = [sys.executable, "-I", str(hook), "--client", client]
        if enforce:
            argv.append("--enforce")
        return subprocess.run(
            argv, input=json.dumps(payload), env=env or self.env, cwd=self.repo, capture_output=True, text=True,
            check=False, timeout=5,
        )

    def run_payload(self, client, payload, *, enforce=True):
        argv = [sys.executable, "-I", str(HOOK), "--client", client]
        if enforce:
            argv.append("--enforce")
        result = subprocess.run(
            argv, input=json.dumps(payload), env=self.env, cwd=self.repo, capture_output=True, text=True,
            check=False, timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def capture(self, client, title="Fixture task"):
        return self.store.capture(
            **self.context.store_args(), origin=self.context.origin, project="fixture", title=title,
            next_step="Verify the hook", execution=Execution(client, "fixture-session", "fixture-session"),
        )["task_key"]

    @staticmethod
    def denied(result):
        return result.get("decision") == "blocked" or (
            result.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"
        )

    def test_unbound_native_edit_is_denied_only_when_enforced(self):
        for client in ("codex", "claude", "opencode"):
            with self.subTest(client=client):
                self.assertTrue(self.denied(self.run_hook(client)))
                self.assertFalse(self.denied(self.run_hook(client, enforce=False)))
        self.store.set_modes(destination=self.context.destination, hook_mode="observe")
        self.assertFalse(self.denied(self.run_hook("codex")))

    def test_unbound_prompt_guides_coordination_without_capturing_raw_text(self):
        prompt = "Fix the fixture-private-prompt issue"
        result = self.run_hook("codex", hook_event_name="UserPromptSubmit", prompt=prompt)
        context = result["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(self.store.list(self.context.profile, self.context.destination), [])
        self.assertNotIn(prompt, context)
        self.assertIn("task list --view open --json", context)
        self.assertIn("Native workers inherit automatically at launch", context)
        self.assertIn("delegate only for an unbound worker with a verified native execution ID", context)
        self.assertIn("Never use worker names or paths as IDs", context)
        self.assertIn("Resume preserves the task state", context)
        self.assertIn("Once the blocker is resolved, send progress with next_step to restore in_progress", context)
        self.assertIn("task coordinate", context)
        self.assertIn("--client codex --session fixture-session", context)
        example, _ = json.JSONDecoder().raw_decode(context[context.index("{"):])
        self.assertEqual(set(example), {"v", "id", "kind", "task", "evidence"})
        self.assertEqual((example["v"], example["kind"]), (1, "close"))
        for field in ("id", "task", "evidence"):
            self.assertIsInstance(example[field], str)
            self.assertTrue(example[field])

    def test_native_edit_skips_cli_imports_and_preserves_parser_fallback(self):
        payload = json.dumps({
            "hook_event_name": "PreToolUse", "cwd": str(self.repo), "session_id": "fixture-session",
            "tool_name": "apply_patch", "tool_input": "*** Begin Patch\n*** Add File: safe.txt\n+ok\n*** End Patch",
        })

        def invoke(*args, hook=HOOK):
            flags = "-IS" if hook == DISPATCHER else "-I"
            return subprocess.run(
                [sys.executable, flags, "-X", "importtime", str(hook), *args],
                input=payload, env=self.env, cwd=self.repo, capture_output=True, text=True, check=False, timeout=5,
            )

        direct = invoke("--client", "codex", "--enforce")
        self.assertEqual(direct.returncode, 0, direct.stderr)
        self.assertTrue(self.denied(json.loads(direct.stdout)))
        dispatched = invoke("--client", "codex", "--enforce", hook=DISPATCHER)
        self.assertEqual(dispatched.returncode, 0, dispatched.stderr)
        self.assertEqual(dispatched.stdout, direct.stdout)
        for hook, result in ((HOOK, direct), (DISPATCHER, dispatched)):
            with self.subTest(hook=hook.name):
                modules = {line.rsplit("|", 1)[-1].strip() for line in result.stderr.splitlines()}
                self.assertIn("pmflow.task_policy", modules)
                unwanted = {"argparse", "dataclasses", "pmflow.task_cli", "uuid"}
                if hook == DISPATCHER:
                    unwanted.update({"pkgutil", "secrets", "random", "hmac"})
                self.assertFalse(unwanted & modules)
        fallback = invoke("--enforce", "--client=codex")
        self.assertEqual(fallback.returncode, 0, fallback.stderr)
        self.assertEqual(fallback.stdout, direct.stdout)
        invalid = invoke("--client", "codex", "--unknown")
        self.assertEqual(invalid.returncode, 2)
        self.assertIn("--unknown", invalid.stderr)

    def test_task_can_be_resumed_across_clients_without_sharing_execution_identity(self):
        key = self.capture("codex")
        self.assertFalse(self.denied(self.run_hook("codex")))
        for client in ("claude", "opencode"):
            with self.subTest(client=client):
                self.assertTrue(self.denied(self.run_hook(client)))
                self.store.resume(key, **self.context.store_args(), execution=Execution(
                    client, "fixture-session", "fixture-session",
                ))
                self.assertFalse(self.denied(self.run_hook(client)))

    def test_dispatcher_matches_native_responses_without_starting_the_claude_journal(self):
        for client, tool, args in (
            ("claude", "Write", {"file_path": "safe.txt"}),
            ("codex", "apply_patch", {"command": "*** Begin Patch\n*** Add File: safe.txt\n+ok\n*** End Patch"}),
            ("opencode", "write", {"path": "safe.txt"}),
        ):
            with self.subTest(client=client):
                common = {"cwd": str(self.repo), "session_id": "fixture-session"}
                start = {**common, "hook_event_name": "SessionStart"}
                edit = {**common, "hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": args}
                for payload in (start, edit):
                    expected = self.run_payload(client, payload)
                    result = self.run_raw(client, payload, hook=DISPATCHER)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout), expected)
                self.assertTrue(self.denied(expected))
                self.capture(client, f"Task for {client}")
                result = self.run_raw(client, edit, hook=DISPATCHER)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), self.run_payload(client, edit))
                self.assertFalse(self.denied(json.loads(result.stdout)))
        self.assertFalse((self.data / "claims").exists())
        self.assertFalse((self.data / "queue").exists())

    def test_lifecycle_heartbeats_are_readable_in_diagnostics(self):
        common = {"cwd": str(self.repo), "session_id": "fixture-session"}
        cases = (
            ("PostToolUse", {"tool_name": "Bash", "tool_input": {"command": "pwd"}}, "lifecycle"),
            ("SubagentStop", {"agent_id": "child"}, "lifecycle"),
            ("PreCompact", {}, "lifecycle"),
            ("SessionEnd", {}, "unbound_checkpoint"),
        )
        for name, fields, route in cases:
            with self.subTest(event=name):
                payload = {**common, **fields, "hook_event_name": name}
                result = self.run_raw("codex", payload, hook=DISPATCHER)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), {})
                with patch.dict(os.environ, {"PM_FLOW_DATA": str(self.data)}):
                    observation = _hook_observations("enforce")["codex"]
                self.assertEqual(observation["status"], "observed")
                self.assertEqual((observation["event"], observation["route"]), (name, route))

    def test_additional_native_hooks_gate_edits_and_report_checkpoints(self):
        session = "fixture-session"
        common = {"session_id": session, "cwd": str(self.repo)}
        cases = {
            "agy": (
                {"conversationId": session, "workspacePaths": [str(self.repo)]},
                "hookEventName", "SessionStart", "PreToolUse", "Stop",
                {"toolCall": {"name": "write_file", "args": {"Path": "safe.txt"}}},
                "decision", "deny", {"decision": "ask"},
            ),
            "gemini": (
                common, "hook_event_name", "SessionStart", "BeforeTool", "AfterAgent",
                {"tool_name": "write_file", "tool_input": {"file_path": "safe.txt"}},
                "decision", "deny", {},
            ),
            "cursor": (
                {"conversation_id": session, "workspace_roots": [str(self.repo)]},
                "hook_event_name", "sessionStart", "preToolUse", "stop",
                {"tool_name": "Write", "tool_input": {"file_path": "safe.txt"}},
                "permission", "deny", {},
            ),
            "omp": (
                common, "hook_event_name", "SessionStart", "PreToolUse", "Stop",
                {"tool_name": "write", "tool_input": {"path": "safe.txt"}},
                "decision", "blocked", {"decision": "allow", "route": "native_edit"},
            ),
            "copilot": (
                common, "hook_event_name", "SessionStart", "PreToolUse", "SessionEnd",
                {"tool_name": "Write", "tool_input": {"file_path": "safe.txt"}},
                "permissionDecision", "deny", {},
            ),
            "qwen": (
                common, "hook_event_name", "SessionStart", "PreToolUse", "SessionEnd",
                {"tool_name": "write_file", "tool_input": {"file_path": "safe.txt"}},
                "permissionDecision", "deny", {},
            ),
            "amp": (
                common, "hook_event_name", "SessionStart", "PreToolUse", "Stop",
                {"tool_name": "native_edit", "tool_input": {"paths": ["safe.txt", "second.txt"]}},
                "decision", "blocked", {"decision": "allow", "route": "native_edit"},
            ),
            "grok": (
                {"sessionId": session, "workspaceRoot": str(self.repo)},
                "hook_event_name", "SessionStart", "PreToolUse", "SessionEnd",
                {"toolName": "search_replace", "toolInput": {"file_path": "safe.txt"}},
                "decision", "deny", {},
            ),
        }
        key = self.capture("codex")
        for client, (identity, event, start, edit, stop, tool, decision, denial, allowed) in cases.items():
            with self.subTest(client=client):
                start_payload = {**identity, event: start}
                edit_payload = {**identity, event: edit, **tool}
                stop_payload = {**identity, event: stop}
                if client == "grok":
                    start_payload["hookEventName"] = "session_start"
                    edit_payload["hookEventName"] = "pre_tool_use"
                    stop_payload["hookEventName"] = "session_end"
                heartbeat = self.data / f"task-hook-{client}.json"
                self.run_payload(client, start_payload)
                self.assertEqual(json.loads(heartbeat.read_text())["route"], "unbound")

                denied = self.run_payload(client, edit_payload)
                if client == "qwen":
                    denied = denied["hookSpecificOutput"]
                self.assertEqual(denied[decision], denial)
                self.run_payload(client, stop_payload)
                self.assertEqual(json.loads(heartbeat.read_text())["route"], "unbound_checkpoint")

                execution = Execution(client, session, session)
                self.store.resume(key, **self.context.store_args(), execution=execution)
                if client in {"amp", "omp"}:
                    allowed = {**allowed, "task_key": key}
                self.assertEqual(self.run_payload(client, edit_payload), allowed)
                self.assertEqual(json.loads(heartbeat.read_text())["decision"], "allow")

                self.run_payload(client, stop_payload)
                observation = json.loads(heartbeat.read_text())
                expected_event = "SessionEnd" if client in {"copilot", "qwen", "grok"} else "Stop"
                self.assertEqual((observation["event"], observation["route"]), (expected_event, "checkpoint"))

    def test_worker_keeps_its_original_task_after_the_parent_switches_tasks(self):
        first = self.capture("claude")
        worker_id = {"agent_id": "fixture-worker"}
        self.run_hook("claude", hook_event_name="SubagentStart", **worker_id)
        second = self.capture("claude", "Another task")
        worker = self.run_hook("claude", hook_event_name="UserPromptSubmit", **worker_id)
        self.assertIn(f"Bound task: {first}", worker["hookSpecificOutput"]["additionalContext"])
        parent = self.run_hook("claude", hook_event_name="UserPromptSubmit")
        self.assertIn(f"Bound task: {second}", parent["hookSpecificOutput"]["additionalContext"])
        mode, binding = self.store.hook_state(
            self.context.destination, Execution("claude", "fixture-session", "fixture-worker"),
        )
        self.assertEqual(mode, "enforce")
        self.assertEqual((binding["task_key"], binding["frozen"]), (first, 1))
        self.assertFalse(self.denied(self.run_hook("claude", **worker_id)))

    def test_opencode_prepare_requires_verified_git_in_a_configured_checkout(self):
        tools = self.data / "fixture-bin"
        tools.mkdir()
        git = tools / "git"
        git.write_text("#!/bin/sh\nexit 2\n")
        git.chmod(0o700)
        self.env["PATH"] = str(tools) + os.pathsep + self.env["PATH"]
        denied = self.run_hook("opencode", hook_event_name="PrepareWorker")
        self.assertTrue(self.denied(denied))
        self.assertEqual(denied["route"], "unknown_context")
        excluded = self.run_hook("opencode", cwd=str(self.excluded), hook_event_name="PrepareWorker")
        self.assertFalse(self.denied(excluded))
        self.assertEqual(excluded["route"], "outside_scope")

    def test_opencode_worker_reservation_survives_parent_switch_and_is_consumed_once(self):
        self.assertTrue(self.denied(self.run_hook("opencode", hook_event_name="PrepareWorker")))
        for cwd in (None, str(self.repo), str(self.personal)):
            with self.subTest(cwd=cwd):
                self.assertTrue(self.denied(self.run_hook(
                    "opencode", cwd=cwd, parent_unknown=True, hook_event_name="PrepareWorker",
                )))
                self.assertTrue(self.denied(self.run_hook("opencode", cwd=cwd, parent_unknown=True)))
        self.assertFalse(self.denied(self.run_hook(
            "opencode", cwd=str(self.excluded), parent_unknown=True, hook_event_name="PrepareWorker",
        )))
        self.assertFalse(self.denied(self.run_hook(
            "opencode", hook_event_name="PrepareWorker", enforce=False,
        )))
        task = self.capture("opencode")
        prepared = self.run_hook("opencode", hook_event_name="PrepareWorker")
        launch_id = prepared["launch_id"]
        self.store.update(task, **self.context.store_args(), origin=self.context.origin,
                          changes={"next_step": "Check the later revision"})
        replacement = self.capture("opencode", "Replacement objective")
        worker = {"agent_id": "first-worker"}
        result = self.run_hook("opencode", hook_event_name="SubagentStart", **worker, launch_id=launch_id)
        self.assertEqual(result["route"], "worker_launch")
        self.assertEqual(self.run_hook("opencode", **worker)["task_key"], task)
        self.assertEqual(self.run_hook("opencode")["task_key"], replacement)
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT revision FROM task_origins").fetchone()[0], 1)

        replay = self.run_hook("opencode", hook_event_name="SubagentStart", agent_id="other", launch_id=launch_id)
        self.assertEqual(replay["route"], "worker_unbound")
        second = self.run_hook("opencode", hook_event_name="PrepareWorker")["launch_id"]
        self.run_hook("opencode", hook_event_name="CancelWorker", launch_id=second)
        cancelled = self.run_hook("opencode", hook_event_name="SubagentStart", agent_id="other", launch_id=second)
        self.assertEqual(cancelled["route"], "worker_unbound")
        self.assertTrue(self.denied(self.run_hook("opencode", parent_unknown=True)))
        self.assertTrue(self.denied(self.run_hook("opencode", parent_unknown=True, cwd=None)))
        self.assertFalse(self.denied(self.run_hook(
            "opencode", parent_unknown=True, cwd=None, enforce=False,
        )))

    def test_worker_keeps_project_destination_only_while_authorized(self):
        config = Path(self.env["XDG_CONFIG_HOME"]) / "pm-flow" / "tasks.toml"
        settings = config.read_text() + """
[[destinations]]
id = "sandbox-board"
profile = "personal"
provider = "fixture"
version = 1
account = "fixture-account"
target = "mock-board-id"

[project_destinations]
"""
        config.write_text(settings + '"team/mock-project" = "sandbox-board"\n')
        context = TaskPolicy.load(config).context(self.repo, project="team/mock-project")
        self.assertEqual(context.destination, "sandbox-board")
        key = self.store.capture(
            **context.store_args(), origin=context.origin, project="team/mock-project", title="Routed task",
            next_step="Check the route", execution=Execution("opencode", "fixture-session", "fixture-session"),
        )["task_key"]
        allowed = {"decision": "allow", "route": "native_edit", "task_key": key}
        self.assertEqual(self.run_hook("opencode"), allowed)
        prompt = self.run_hook("opencode", hook_event_name="UserPromptSubmit")
        self.assertIn(f"Bound task: {key}", prompt["context"])
        worker = {"agent_id": "fixture-worker"}
        self.run_hook("opencode", hook_event_name="SubagentStart", **worker)
        default = self.capture("opencode")
        self.assertEqual(self.run_hook("opencode")["task_key"], default)
        self.assertEqual(self.run_hook("opencode", **worker), allowed)
        (self.repo / "redirect").symlink_to(self.excluded, target_is_directory=True)
        self.assertTrue(self.denied(self.run_hook(
            "opencode", **worker, tool_input={"filePath": "redirect/target.txt"},
        )))

        config.write_text(settings + '"team/mock-project" = "fixture-board"\n')
        self.assertTrue(self.denied(self.run_hook("opencode", **worker)))
        prompt = self.run_hook("opencode", hook_event_name="UserPromptSubmit", **worker)
        self.assertEqual(prompt["route"], "unbound")

    def test_native_symlink_and_patch_move_escape_are_denied_even_when_bound(self):
        (self.repo / "redirect").symlink_to(self.excluded, target_is_directory=True)
        self.capture("claude")
        self.assertFalse(self.denied(self.run_hook("claude")))
        self.assertTrue(self.denied(self.run_hook("claude", tool_input={"file_path": "redirect/target.txt"})))
        self.capture("codex", "Verify patch moves")
        self.assertFalse(self.denied(self.run_hook("codex")))
        self.assertTrue(self.denied(self.run_hook("codex", tool_input={
            "command": "*** Begin Patch\n*** Update File: safe.txt\n"
                       "*** Move to: ../personal/excluded/target.txt\n@@\n-ok\n+updated\n*** End Patch",
        })))

    def test_unbound_stop_in_personal_root_persists_a_sanitized_checkpoint(self):
        omissions = self.data / "task-hook-omissions-codex.json"
        for cwd in (self.outside, self.excluded):
            with self.subTest(cwd=cwd):
                self.run_hook("codex", hook_event_name="Stop", cwd=str(cwd))
                self.assertFalse(omissions.exists())

        self.run_hook(
            "codex", hook_event_name="Stop", cwd=str(self.personal),
            last_assistant_message="fixture-private-message", transcript_path="fixture-private-transcript",
        )
        original = omissions.read_text()
        self.assertLess(len(original), 512)
        [checkpoint] = json.loads(original)["checkpoints"]
        self.assertEqual(set(checkpoint), {"seen_at", "execution"})
        self.assertGreater(checkpoint["seen_at"], 0)
        self.assertRegex(checkpoint["execution"], r"^[a-f0-9]{64}$")
        for private in (str(self.personal), "fixture-session", "fixture-private"):
            self.assertNotIn(private, original)
        self.assertEqual(omissions.stat().st_mode & 0o777, 0o600)

        self.run_hook("codex", hook_event_name="UserPromptSubmit", cwd=str(self.personal))
        heartbeat = json.loads((self.data / "task-hook-codex.json").read_text())
        self.assertEqual(heartbeat["event"], "UserPromptSubmit")
        self.run_hook("codex", hook_event_name="Stop", cwd=str(self.excluded))
        self.assertEqual(omissions.read_text(), original)

    def test_unbound_checkpoint_history_is_bounded(self):
        omissions = self.data / "task-hook-omissions-codex.json"
        history = [{"seen_at": index, "execution": format(index, "064x")} for index in range(1, 129)]
        omissions.write_text(json.dumps({"checkpoints": history}))
        omissions.chmod(0o600)

        self.run_hook("codex", hook_event_name="Stop", cwd=str(self.personal))
        checkpoints = json.loads(omissions.read_text())["checkpoints"]
        self.assertEqual(len(checkpoints), 128)
        self.assertEqual(checkpoints[:-1], history[1:])
        self.assertGreater(checkpoints[-1]["seen_at"], history[-1]["seen_at"])
        self.assertLessEqual(omissions.stat().st_size, 32768)

    def test_opaque_shell_is_observed_and_heartbeat_omits_payload_and_identity(self):
        result = self.run_hook(
            "opencode", tool_name="bash", tool_input={"command": "fixture-sensitive-command"},
            prompt="fixture-sensitive-prompt", transcript_path="fixture-sensitive-transcript",
        )
        self.assertEqual(result, {"decision": "observe", "route": "opaque"})
        heartbeat_path = self.data / "task-hook-opencode.json"
        heartbeat_text = heartbeat_path.read_text()
        heartbeat = json.loads(heartbeat_text)
        self.assertEqual(set(heartbeat), {"seen_at", "event", "decision", "route", "enabled"})
        self.assertGreater(heartbeat.pop("seen_at"), 0)
        self.assertEqual(heartbeat, {"event": "PreToolUse", "decision": "observe", "route": "opaque", "enabled": True})
        for private in (str(self.repo), "fixture-session", "fixture-sensitive"):
            self.assertNotIn(private, heartbeat_text)
        self.assertEqual(heartbeat_path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(self.denied(self.run_hook("opencode")))

    def test_agy_pretool_passthrough_always_emits_ask(self):
        payload = {
            "conversationId": "fixture-session",
            "workspacePaths": [str(self.outside)],
            "hookEventName": "PreToolUse",
            "toolCall": {"name": "write_file", "args": {"Path": str(self.outside / "note.txt")}},
        }
        self.assertEqual(self.run_payload("agy", payload), {"decision": "ask"})
        self.assertEqual(self.run_payload("agy", payload, enforce=False), {"decision": "ask"})
        (Path(self.env["XDG_CONFIG_HOME"]) / "pm-flow" / "tasks.toml").unlink()
        self.assertEqual(self.run_payload("agy", payload), {"decision": "ask"})

    def test_depth_guard_silences_the_hook(self):
        heartbeat = self.data / "task-hook-claude.json"
        result = self.run_raw(
            "claude", {"hook_event_name": "SessionStart", "cwd": str(self.repo), "session_id": "fixture-session"},
            env={**self.env, "PM_DEPTH": "1"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertFalse(heartbeat.exists())

    def test_zero_headless_value_still_runs_the_hook(self):
        heartbeat = self.data / "task-hook-claude.json"
        result = self.run_raw(
            "claude", {"hook_event_name": "SessionStart", "cwd": str(self.repo), "session_id": "fixture-session"},
            env={**self.env, "PM_HEADLESS": "0"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(heartbeat.exists())
        self.assertNotEqual(result.stdout, "")

    def test_capture_records_one_redacted_payload(self):
        captures = self.data / "captures"
        payload = {
            "hook_event_name": "PreToolUse", "cwd": str(self.repo), "session_id": "fixture-session",
            "tool_name": "Write", "tool_input": {"file_path": "safe.txt", "content": "fixture-private-content"},
            "prompt": "fixture-private-prompt", "last_assistant_message": "fixture-private-answer",
        }
        result = self.run_raw("claude", payload, env={**self.env, "PM_HOOK_CAPTURE_DIR": str(captures)})
        self.assertEqual(result.returncode, 0, result.stderr)
        files = sorted(captures.glob("*.json"))
        self.assertEqual(len(files), 1)
        text = files[0].read_text()
        record = json.loads(text)
        self.assertEqual((record["client"], record["entry"]), ("claude", "task-tracking"))
        self.assertEqual(record["payload"]["hook_event_name"], "PreToolUse")
        self.assertEqual(record["payload"]["tool_input"]["file_path"], "safe.txt")
        self.assertNotIn("fixture-private", text)

    def test_headless_child_captures_nothing(self):
        captures = self.data / "captures"
        result = self.run_raw(
            "claude", {"hook_event_name": "SessionStart", "cwd": str(self.repo), "session_id": "fixture-session"},
            env={**self.env, "PM_HOOK_CAPTURE_DIR": str(captures), "PM_HEADLESS": "1"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertFalse(captures.exists())
