#!/usr/bin/env -S python3 -I
"""Map native agent hook events to opt-in, local PM task checks."""

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pmflow import paths, state
from pmflow.task_policy import IDENTIFIER, TaskPolicy, _config_path
from pmflow.task_store import Execution, TaskError, TaskStore

CLIENTS = ("codex", "claude", "opencode")
PATCH_PREFIXES = (
    "*** Add File: ",
    "*** Delete File: ",
    "*** Update File: ",
    "*** Move to: ",
)
CONTEXT_EVENTS = {"SessionStart", "UserPromptSubmit"}
HOOK_EVENTS = CONTEXT_EVENTS | {"PreToolUse", "SubagentStart", "Stop"}
UNKNOWN_ID = "Native execution identity is unavailable. Check the PM Task integration status."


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
    if tool == "apply_patch" and client in {"codex", "opencode"}:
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
    matching = (client == "claude" and tool in {"Edit", "Write"}) or (
        client == "opencode" and tool in {"edit", "write"}
    )
    if not matching:
        return None
    if not isinstance(payload, dict):
        return ()
    fields = ("file_path",) if client == "claude" else ("filePath", "path", "file_path")
    values = [payload[key] for key in fields if key in payload]
    if len(values) != 1 or not isinstance(values[0], str) or not values[0]:
        return ()
    return (values[0],)


def _previous(store: TaskStore, execution: Execution | None) -> dict | None:
    if execution is None:
        return None
    with store.transaction() as db:
        row = store._bound(db, execution, "personal")
    return dict(row) if row else None


def _outcome(client: str, value: dict, enforce: bool) -> dict:
    reason = value.get("reason")
    if client == "opencode":
        return value
    if value.get("decision") == "blocked" and enforce:
        return {"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }}
    if value.get("context"):
        return {"hookSpecificOutput": {
            "hookEventName": value["event"], "additionalContext": value["context"],
        }}
    return {"systemMessage": reason} if reason and value.get("visible") else {}


def _summary(binding: dict | None, execution: Execution | None) -> str:
    rule = "PM Flow: reuse the task for the same outcome. Search or capture before starting a new outcome."
    if not execution:
        return f"{rule}\n{UNKNOWN_ID}"
    options = f"--client {execution.client} --session {execution.session_id}"
    if execution.execution_id != execution.session_id:
        options += f" --execution {execution.execution_id}"
    rule += f"\nUse pm-scaffold.py task status {options}. Pass the same options to start, resume or update."
    if binding:
        return f"{rule}\nBound task: {binding['task_key']} ({binding['state']})."
    return f"{rule}\nThis execution has no task. Bind a task before a covered edit."


def evaluate(client: str, event: dict, policy: TaskPolicy, store: TaskStore, enabled: bool) -> dict:
    kind = event.get("hook_event_name")
    if not isinstance(kind, str) or kind not in HOOK_EVENTS:
        return {"decision": "observe", "route": "unsupported"}
    execution = execution_for(client, event)
    cwd = event.get("cwd")
    if not isinstance(cwd, str) or not Path(cwd).is_absolute():
        return {"decision": "observe", "route": "unknown_context", "reason": UNKNOWN_ID}
    targets = tool_targets(client, event) if kind == "PreToolUse" else None
    if kind == "PreToolUse" and targets is None:
        return {"decision": "observe", "route": "opaque"}
    parent = None
    if kind == "SubagentStart" and execution and execution.execution_id != execution.session_id:
        parent_id = event.get("parent_agent_id") or execution.session_id
        if _identifier(parent_id):
            parent = Execution(client, execution.session_id, parent_id)
    mode, previous = store.hook_state(policy.destination, parent or execution)
    enforce = enabled and mode == "enforce"
    category = previous["scope"].removeprefix("category:") if (
        previous and previous["scope"].startswith("category:")
    ) else None
    target_verified = bool(targets)
    launch = None
    if targets:
        try:
            launch = policy.context(cwd, category=category, targets=targets)
        except TaskError:
            target_verified = False
    try:
        if launch is None:
            launch = policy.context(cwd, category=category)
    except TaskError as exc:
        if previous and targets is not None and enforce:
            return {
                "decision": "blocked", "route": "changed_context",
                "reason": "Effective work scope changed. Start a session in the target scope before editing.",
            }
        if exc.code == "category_required":
            for candidate in sorted(policy.categories):
                try:
                    policy.context(cwd, category=candidate)
                except TaskError:
                    continue
                if kind in CONTEXT_EVENTS:
                    return {"decision": "observe", "route": "category_required", "event": kind,
                            "context": _summary(None, execution) + "\nUse an explicit personal --category."}
                if kind == "Stop" and execution:
                    return {"decision": "observe", "route": "unbound_checkpoint"}
                if targets is not None:
                    return {"decision": "blocked" if enforce and execution else "observe",
                            "route": "category_required", "reason": "Bind a task with an explicit personal category.",
                            "visible": True}
                break
        return {"decision": "observe", "route": "outside_scope"}

    if kind == "SubagentStart":
        if not (parent and execution and previous):
            return {"decision": "observe", "route": "worker_unbound"}
        try:
            store.inherit(execution, parent, expected_reference=previous["task_key"], **launch.store_args())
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
    if kind == "Stop":
        if not execution:
            return {"decision": "observe", "route": "identity_unverified"}
        return {"decision": "observe", "route": "checkpoint" if binding else "unbound_checkpoint"}

    reason = "No durable PM task is linked. Run pm-scaffold.py task start or resume before editing."
    if not execution:
        return {"decision": "observe", "route": "identity_unverified", "reason": UNKNOWN_ID, "visible": True}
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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client", choices=CLIENTS, required=True)
    parser.add_argument("--enforce", action="store_true")
    args = parser.parse_args()
    if any(os.environ.get(key) for key in ("PM_HEADLESS", "CONFIG_DRIFT_REVIEW_CHILD", "CLAUDE_AUTO_TITLE_INTERNAL")):
        return
    try:
        payload = json.load(sys.stdin)
    except (ValueError, UnicodeError):
        return
    if not isinstance(payload, dict):
        return
    policy = None
    store = None
    try:
        if not os.path.lexists(_config_path()):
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
        _heartbeat(args.client, payload.get("hook_event_name"), result, args.enforce)
        if result["route"] == "unbound_checkpoint" and store is not None:
            execution = execution_for(args.client, payload)
            if execution is not None:
                _record_unbound(args.client, execution, store)
    except (OSError, TaskError):
        print("PM Task integration could not record hook health.", file=sys.stderr)
    print(json.dumps(_outcome(args.client, result, args.enforce), ensure_ascii=False))


if __name__ == "__main__":
    main()
