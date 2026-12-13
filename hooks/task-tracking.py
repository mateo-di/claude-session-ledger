#!/usr/bin/env -S python3 -I
"""Map native agent hook events to opt-in, local PM task checks."""

import hashlib
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pmflow import hook_event, hookguard, paths, state
from pmflow.task_policy import HOOK_CLIENTS, IDENTIFIER, TaskPolicy, _config_path
from pmflow.task_store import Execution, TaskError, TaskStore

PATCH_PREFIXES = (
    "*** Add File: ",
    "*** Delete File: ",
    "*** Update File: ",
    "*** Move to: ",
)
CONTEXT_EVENTS = {"SessionStart", "UserPromptSubmit"}
WORKER_EVENTS = {"PrepareWorker", "CancelWorker"}
HOOK_EVENTS = frozenset(hook_event.KINDS) | WORKER_EVENTS
UNKNOWN_ID = "Native execution identity is unavailable. Check the PM Task integration status."
NATIVE_WRITES = {
    "agy": ({"edit_file", "write_file"}, ("Path", "path")),
    "amp": ({"native_edit"}, ()),
    "claude": ({"Edit", "Write"}, ("file_path",)),
    "copilot": ({"Edit", "Write"}, ("file_path", "path")),
    "cursor": ({"Edit", "Write", "StrReplace", "MultiEdit", "NotebookEdit", "edit_file", "write_file"},
               ("file_path", "path", "target_file")),
    "gemini": ({"write_file", "replace"}, ("file_path", "path")),
    "grok": ({"Edit", "Write", "edit", "write", "edit_file", "write_file", "replace",
              "search_replace", "hashline_edit", "apply_patch"},
             ("file_path", "filePath", "path")),
    "omp": ({"edit", "write", "ast_edit"}, ("path", "file_path", "_path")),
    "opencode": ({"edit", "write"}, ("filePath", "path", "file_path")),
    "pi": ({"edit", "write"}, ("path",)),
    "qwen": ({"write_file", "replace", "edit_file", "edit"}, ("file_path", "path")),
}


native_payload = hook_event.normalize


def _identifier(value: object) -> bool:
    return isinstance(value, str) and bool(IDENTIFIER.fullmatch(value))


def execution_for(client: str, event: dict) -> Execution | None:
    session = event.get("session_id")
    child = event.get("agent_id")
    if not _identifier(session) or (child is not None and not _identifier(child)):
        return None
    if event.get("parent_unknown") or (event.get("is_subagent") and not child):
        return None
    return Execution(client, session, child or session)


def tool_targets(client: str, event: dict) -> tuple[str, ...] | None:
    """None denotes an opaque route, an empty tuple denotes a malformed native edit."""
    tool = event.get("tool_name")
    payload = event.get("tool_input")
    copilot_patch = client == "copilot" and tool == "Edit" and (
        isinstance(payload, str) or isinstance(payload, dict) and (
            "patch" in payload or str(payload.get("input", "")).startswith("*** Begin Patch")
        )
    )
    if (tool == "apply_patch" and client in {"codex", "grok", "opencode"}) or copilot_patch:
        if isinstance(payload, dict):
            payload = next(
                (payload[key] for key in ("command", "input", "patchText", "patch") if key in payload),
                None,
            )
        if not isinstance(payload, str):
            return ()
        lines = payload.replace("\r\n", "\n").rstrip("\n").split("\n")
        if len(lines) < 3 or lines[0] != "*** Begin Patch" or lines[-1] != "*** End Patch":
            return ()
        targets = []
        for line in lines[1:-1]:
            for prefix in PATCH_PREFIXES:
                if line.startswith(prefix):
                    targets.append(line.removeprefix(prefix).removesuffix("\r"))
                    break
            else:
                if line.startswith("*** ") and line != "*** End of File":
                    return ()
        return tuple(targets) if all(targets) else ()
    tools, fields = NATIVE_WRITES.get(client, ((), ()))
    if not isinstance(tool, str) or tool not in tools:
        return None
    if not isinstance(payload, dict):
        return ()
    values = [payload[key] for key in fields if key in payload]
    if client == "amp" or (client == "omp" and "paths" in payload):
        paths = payload.get("paths")
        if (not isinstance(paths, list) or not paths
                or any(not isinstance(path, str) or not path for path in paths)
                or any(value not in paths for value in values)):
            return ()
        return tuple(paths)
    if len(values) != 1 or not isinstance(values[0], str) or not values[0]:
        return ()
    return (values[0],)


def _previous(store: TaskStore, execution: Execution | None) -> dict | None:
    if execution is None:
        return None
    with store.transaction() as db:
        row = store._bound(db, execution, "personal")
    return dict(row) if row else None


def _outcome(client: str, value: dict, enforce: bool, native: dict) -> dict:
    reason = value.get("reason")
    context = value.get("context")
    if client in {"amp", "omp", "opencode", "pi"}:
        return value
    if client == "copilot":
        if value.get("decision") == "blocked" and enforce:
            return {"permissionDecision": "deny", "permissionDecisionReason": reason}
        return {"additionalContext": context} if context and value["event"] in CONTEXT_EVENTS else {}
    if value.get("decision") == "blocked" and enforce:
        if client in {"agy", "gemini", "grok"}:
            return {"decision": "deny", "reason": reason}
        if client == "cursor":
            return {"permission": "deny", "user_message": reason, "agent_message": reason}
        return {"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }}
    if client == "agy":
        if native.get("hookEventName") == "PreToolUse":
            return {"decision": "ask"}
        if native.get("hookEventName") == "Stop":
            return {"decision": "stop"}
        if context and (value["event"] == "SessionStart" or native.get("invocationNum") == 0):
            return {"injectSteps": [{"systemMessage": {"systemMessage": context}}]}
        return {}
    if client == "cursor":
        return {"additional_context": context} if context else {}
    if client == "grok":
        return {}
    if context:
        return {"hookSpecificOutput": {
            "hookEventName": native.get("hook_event_name") if client == "gemini" else value["event"],
            "additionalContext": context,
        }}
    return {"systemMessage": reason} if reason and value.get("visible") else {}


def _execution_options(execution: Execution) -> str:
    options = f"--client {execution.client} --session {execution.session_id}"
    if execution.execution_id != execution.session_id:
        options += f" --execution {execution.execution_id}"
    return options


def _summary(binding: dict | None, execution: Execution | None) -> str:
    rule = "PM Flow: reuse the task for the same outcome. Search or capture before starting a new outcome."
    if not execution:
        return f"{rule}\n{UNKNOWN_ID}"
    options = _execution_options(execution)
    if binding and binding["scope"].startswith("category:"):
        options += f" --category {binding['scope'].removeprefix('category:')}"
    rule += f"\nUse pm-scaffold.py task status {options} to check the current binding."
    if not binding and execution.execution_id != execution.session_id:
        return f"{rule}\nNo task inherited. Ask the parent coordinator to verify the worker binding before editing."
    if not binding:
        rule += ("\nFor a handoff, run pm-scaffold.py task list --view open --json in the project."
                 " Match the blocker and next step before resuming the same task by key.")
    if binding and binding.get("frozen"):
        rule += " Keep the task inherited at launch. Report progress or a blocker on that task only."
    else:
        rule += (
            "\nBefore the first edit or worker launch, start or resume the task and confirm it is in progress."
            " Coordinate locally without asking the user to manage PM."
            f" Use pm-scaffold.py task coordinate '<JSON>' {options} --json."
            " Send v=1, a unique id per event (reuse it on retry), and kind."
            " Use start with stable ref, title, next_step and the authorized project when known for a new objective,"
            " or resume with task for an existing one. Native workers inherit automatically at launch."
            " Use delegate only for an unbound worker with a verified native execution ID."
            " Never use worker names or paths as IDs."
            " Resolve ambiguous matches before editing. Resume preserves the task state."
            " Once the blocker is resolved, send progress with next_step to restore in_progress before editing."
            " When waiting on input, record block with blocker, unblock and next_step before stopping."
            " After verifying the result, close with only"
            ' {"v":1,"id":"<unique-id>","kind":"close","task":"<PM-key>","evidence":"<verified result>"}.'
            " Replace placeholders and keep evidence a short string. Never copy prompts or private data into signals."
        )
    if binding:
        return f"{rule}\nBound task: {binding['task_key']} ({binding['state']})."
    return f"{rule}\nThis execution has no task. Bind a task before a covered edit."


def evaluate(client: str, event: dict, policy: TaskPolicy, store: TaskStore, enabled: bool) -> dict:
    kind = event.get("hook_event_name")
    if not isinstance(kind, str) or kind not in HOOK_EVENTS:
        return {"decision": "observe", "route": "unsupported"}
    targets = tool_targets(client, event) if kind == "PreToolUse" else None
    envelope = hook_event.event_envelope(client, event, targets=targets)
    if envelope is not None:
        session = envelope["session"]
        execution = Execution(client, session["native_id"], session["execution_id"])
        cwd = envelope["cwd"]
        if envelope["kind"] == "tool.pre" and targets is not None:
            targets = tuple(envelope["tool"]["targets"])
    else:
        # Metadata errors must not bypass the existing edit and identity checks.
        execution = execution_for(client, event)
        cwd = event.get("cwd")
    launch_id = event.get("launch_id") if client == "opencode" else None
    if kind in WORKER_EVENTS and client != "opencode":
        return {"decision": "observe", "route": "worker_unbound"}
    if kind == "CancelWorker":
        if execution and _identifier(launch_id):
            store.cancel_worker_launch(launch_id, execution, "personal")
        return {"decision": "observe", "route": "worker_cancelled"}
    unresolved_worker = client == "opencode" and bool(event.get("parent_unknown"))
    if not isinstance(cwd, str) or not Path(cwd).is_absolute():
        if (enabled and (kind == "PrepareWorker" or (
                unresolved_worker and targets is not None
        )) and store.modes()["hook_mode"] == "enforce"):
            return {"decision": "blocked", "route": "unknown_context", "reason": UNKNOWN_ID}
        return {"decision": "observe", "route": "unknown_context", "reason": UNKNOWN_ID}
    if kind in {"PostToolUse", "PreCompact", "SubagentStop"}:
        return {"decision": "observe", "route": "lifecycle"}
    if kind == "PreToolUse" and targets is None:
        return {"decision": "observe", "route": "opaque"}
    parent = None
    if kind == "SubagentStart" and execution and execution.execution_id != execution.session_id:
        parent_id = event.get("parent_agent_id")
        if parent_id is None:
            parent_id = execution.session_id
        if _identifier(parent_id):
            parent = Execution(client, execution.session_id, parent_id)
    # Resolve the bound project's current route before checking the stored destination and context.
    mode, previous = store.hook_state(None, parent or execution)
    if kind == "SubagentStart" and client == "opencode" and "launch_id" in event:
        if not parent or not _identifier(launch_id):
            return {"decision": "observe", "route": "worker_unbound"}
        previous = store.worker_launch(launch_id, parent, "personal")
    project = previous["project"] if previous else None
    enforce = enabled and mode == "enforce"
    category = previous["scope"].removeprefix("category:") if (
        previous and previous["scope"].startswith("category:")
    ) else None
    target_verified = bool(targets)
    launch = None
    if targets:
        try:
            launch = policy.context(cwd, category=category, targets=targets, project=project)
        except TaskError:
            target_verified = False
    try:
        if launch is None:
            launch = policy.context(cwd, category=category, project=project)
    except TaskError as exc:
        if previous and targets is not None and enforce:
            return {
                "decision": "blocked", "route": "changed_context",
                "reason": "Effective work scope changed. Start a session in the target scope before editing.",
            }
        if exc.code == "unknown_context" and (targets is not None or kind == "PrepareWorker") and enforce:
            physical = Path(cwd).resolve()
            if (any(physical.is_relative_to(root) for root in policy.repositories)
                    and not any(physical.is_relative_to(root) for root in policy.excluded_roots)):
                return {"decision": "blocked", "route": "unknown_context",
                        "reason": "PM Flow could not verify this worktree. Retry after Git identity is available."}
        if exc.code == "category_required":
            for candidate in sorted(policy.categories):
                try:
                    policy.context(cwd, category=candidate)
                except TaskError:
                    continue
                if kind in CONTEXT_EVENTS:
                    return {"decision": "observe", "route": "category_required", "event": kind,
                            "context": _summary(None, execution) + "\nUse an explicit personal --category."}
                if kind == "PrepareWorker":
                    return {"decision": "blocked" if enforce else "observe", "route": "category_required",
                            "reason": f"Link a task with --category {candidate} before delegating."}
                if kind in {"Stop", "SessionEnd"} and execution:
                    return {"decision": "observe", "route": "unbound_checkpoint"}
                if targets is not None:
                    return {"decision": "blocked" if enforce and (execution or unresolved_worker) else "observe",
                            "route": "category_required", "reason": "Bind a task with an explicit personal category.",
                            "visible": True}
                break
        return {"decision": "observe", "route": "outside_scope"}

    if kind == "PrepareWorker":
        if not execution:
            return {"decision": "blocked" if enforce else "observe", "route": "identity_unverified",
                    "reason": UNKNOWN_ID}
        try:
            launch_id = store.prepare_worker_launch(execution, **launch.store_args())
        except (TaskError, sqlite3.Error):
            return {
                "decision": "blocked" if enforce else "observe", "route": "worker_unbound",
                "reason": "Start or resume the PM Flow objective before delegating. "
                          f"Use pm-scaffold.py task coordinate with {_execution_options(execution)}.",
            }
        return {"decision": "observe", "route": "worker_prepared", "launch_id": launch_id, "enforcing": enforce}

    if kind == "SubagentStart":
        if not (parent and execution and previous):
            return {"decision": "observe", "route": "worker_unbound"}
        try:
            store.inherit(
                execution, parent, expected_reference=previous["task_key"], launch_id=launch_id,
                require_unambiguous=client == "codex" and event.get("parent_agent_id") is None,
                **launch.store_args(),
            )
        except TaskError:
            return {"decision": "observe", "route": "worker_unbound"}
        return {"decision": "observe", "route": "worker_launch"}

    binding = previous if previous and all(previous[key] == value for key, value in launch.store_args().items()) else None
    if kind in CONTEXT_EVENTS:
        return {
            "decision": "observe", "route": "bound" if binding else "unbound",
            "event": kind, "context": _summary(binding, execution),
            "task_key": binding["task_key"] if binding else None,
        }
    if kind in {"Stop", "SessionEnd"}:
        if not execution:
            return {"decision": "observe", "route": "identity_unverified"}
        return {"decision": "observe", "route": "checkpoint" if binding else "unbound_checkpoint"}

    if not execution:
        decision = "blocked" if enforce and unresolved_worker else "observe"
        return {"decision": decision, "route": "identity_unverified", "reason": UNKNOWN_ID, "visible": True}
    reason = ("No durable PM task is linked. Run pm-scaffold.py task start or resume before editing. "
              f"Use {_execution_options(execution)}.")
    if not targets:
        reason = "The native edit's effective target could not be verified."
    elif not target_verified:
        reason = "The native edit targets an unknown or excluded PM task context."
    elif binding and binding["state"] == "in_progress":
        return {"decision": "allow", "route": "native_edit", "task_key": binding["task_key"]}
    elif binding:
        reason = f"Task {binding['task_key']} is {binding['state']}. Record its current state before editing."
    return {"decision": "blocked" if enforce else "observe", "route": "native_edit", "reason": reason, "visible": True}


def _heartbeat(client: str, kind: object, result: dict, enabled: bool) -> None:
    state.write_json(paths.data_dir() / f"task-hook-{client}.json", {
        "seen_at": time.time(), "event": kind if isinstance(kind, str) and kind in HOOK_EVENTS else None,
        "decision": result["decision"], "route": result["route"], "enabled": enabled,
    })


def _record_unbound(client: str, execution: Execution, store: TaskStore) -> None:
    file = paths.data_dir() / f"task-hook-omissions-{client}.json"
    identity = f"{execution.session_id}\0{execution.execution_id}".encode()
    sample = {"seen_at": time.time(), "execution": hashlib.sha256(identity).hexdigest()}
    with store._lock(file.with_suffix(".lock"), 0.05):
        try:
            checkpoints = json.loads(file.read_text())["checkpoints"]
        except (FileNotFoundError, ValueError, KeyError, TypeError):
            checkpoints = []
        if not isinstance(checkpoints, list):
            checkpoints = []
        state.write_json(file, {"checkpoints": [*checkpoints[-127:], sample]})


def _arguments():
    # The adapters use just these two forms on every edit.
    argv = sys.argv[1:]
    match argv:
        case ["--client", client] | ["--client", client, "--enforce"] if client in HOOK_CLIENTS:
            return SimpleNamespace(client=client, enforce=len(argv) == 3)

    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client", choices=HOOK_CLIENTS, required=True)
    parser.add_argument("--enforce", action="store_true")
    return parser.parse_args(argv)


def main() -> None:
    args = _arguments()
    headless = hookguard.headless()
    if headless and args.client != "opencode":
        return
    if args.client in {"claude", "cursor"} and os.environ.get("GROK_HOOK_EVENT"):
        return
    try:
        native = json.load(sys.stdin)
    except (ValueError, UnicodeError):
        return
    if not isinstance(native, dict):
        return
    if headless:
        if native.get("hook_event_name") == "PrepareWorker":
            print(json.dumps({"decision": "observe", "route": "headless"}))
        return
    hookguard.capture(args.client, native, entry="task-tracking")
    payload = native_payload(args.client, native)
    policy = None
    store = None
    try:
        if not os.path.lexists(_config_path()):
            if args.client == "opencode" and payload.get("hook_event_name") == "PrepareWorker":
                print(json.dumps({"decision": "observe", "route": "policy_missing"}))
            if args.client == "agy" and native.get("hookEventName") == "PreToolUse":
                print(json.dumps({"decision": "ask"}))
            return
        policy = TaskPolicy.load()
        store = TaskStore()
        result = evaluate(args.client, payload, policy, store, args.enforce)
    except (OSError, TaskError, sqlite3.Error, RuntimeError):
        # Context and configuration errors carry no data from the native tool.
        result = {
            "decision": "observe", "route": "unavailable",
            "reason": "PM Task registration could not verify its local state.", "visible": True,
        }
        if (
            args.enforce
            and policy is not None
            and store is not None
            and payload.get("hook_event_name") == "PreToolUse"
            and tool_targets(args.client, payload) is not None
        ):
            try:
                if store.modes(policy.destination)["hook_mode"] == "enforce" and _previous(
                    store, execution_for(args.client, payload),
                ):
                    result["decision"] = "blocked"
            except (OSError, TaskError, sqlite3.Error, RuntimeError):
                pass
    try:
        if payload.get("hook_event_name") not in WORKER_EVENTS:
            _heartbeat(args.client, payload.get("hook_event_name"), result, args.enforce)
        if result["route"] == "unbound_checkpoint" and store is not None:
            execution = execution_for(args.client, payload)
            if execution is not None:
                _record_unbound(args.client, execution, store)
    except (OSError, TaskError):
        print("PM Task integration could not record hook health.", file=sys.stderr)
    print(json.dumps(_outcome(args.client, result, args.enforce, native), ensure_ascii=False))


if __name__ == "__main__":
    main()
