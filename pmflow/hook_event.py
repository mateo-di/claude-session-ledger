"""Normalize hook inputs and project them onto the in-memory pm.event.v1 contract."""

import os
import re
import time

KINDS = {
    "SessionStart": "session.start",
    "SessionEnd": "session.end",
    "UserPromptSubmit": "prompt.submit",
    "PreToolUse": "tool.pre",
    "PostToolUse": "tool.post",
    "SubagentStart": "subagent.start",
    "SubagentStop": "subagent.stop",
    "Stop": "turn.stop",
    "PreCompact": "compact.pre",
}

ALIASES = {
    "agy": {"PreInvocation": "UserPromptSubmit"},
    "copilot": {"sessionStart": "SessionStart", "sessionEnd": "SessionEnd", "userPromptSubmitted": "UserPromptSubmit",
                "preToolUse": "PreToolUse", "postToolUse": "PostToolUse", "subagentStart": "SubagentStart",
                "subagentStop": "SubagentStop", "agentStop": "Stop"},
    "cursor": {"sessionStart": "SessionStart", "preToolUse": "PreToolUse", "beforeSubmitPrompt": "UserPromptSubmit",
               "stop": "Stop", "sessionEnd": "SessionEnd", "subagentStart": "SubagentStart"},
    "gemini": {"BeforeTool": "PreToolUse", "AfterTool": "PostToolUse", "BeforeAgent": "UserPromptSubmit",
               "AfterAgent": "Stop", "PreCompress": "PreCompact"},
    "grok": {"StopFailure": "Stop", "session_start": "SessionStart", "user_prompt_submit": "UserPromptSubmit",
             "pre_tool_use": "PreToolUse", "stop": "Stop", "stop_failure": "Stop", "session_end": "SessionEnd"},
    "omp": {"session_shutdown": "SessionEnd"},
    "pi": {"session_shutdown": "SessionEnd"},
}

# Native capabilities describe the available events. Only Claude has a transcript reader today.
CAPABILITIES = {
    client: {
        "session_end": client not in {"agy", "opencode", "amp"},
        "pre_tool_block": True,
        "tool_post": client in {"claude", "codex", "opencode", "agy", "gemini", "qwen"},
        "subagent_ids": client in {"claude", "codex", "opencode", "copilot", "omp", "qwen"},
        "transcript_reader": client == "claude",
        "headless_backend": True,
        "context_injection": client != "grok",
    }
    for client in ("claude", "codex", "opencode", "agy", "gemini", "copilot", "omp", "pi", "qwen",
                   "cursor", "amp", "grok")
}
TRANSCRIPTS = {
    "claude": "claude-jsonl-v1", "codex": "codex-rollout-v1", "agy": "agy-jsonl-v1", "gemini": "gemini-json-v1",
    "copilot": "copilot-jsonl-v1", "qwen": "qwen-jsonl-v1", "omp": "omp-jsonl-v1", "pi": "pi-jsonl-v1",
}
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_TOOL = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:-]{0,127}")
_VERSION = re.compile(r"[0-9][A-Za-z0-9.+-]{0,63}")


def normalize(client: str, native: dict) -> dict:
    """Keep native arguments available to the local decision code only."""
    event = native.get("hook_event_name")
    if client == "agy":
        event = native.get("hookEventName")
        tool = native.get("toolCall")
        tool = tool if isinstance(tool, dict) else {}
        session = native.get("conversationId")
        root = native.get("rootConversationId")
        payload = {
            "cwd": native.get("cwd"), "workspace_roots": native.get("workspacePaths"),
            "session_id": session, "parent_unknown": bool(root and root != session),
            "tool_name": tool.get("name"), "tool_input": tool.get("args"),
            "transcript_path": native.get("transcriptPath"), "client_version": native.get("client_version"),
        }
    elif client == "grok":
        event = event or native.get("hookEventName")
        payload = {
            "cwd": native.get("cwd") or native.get("workspaceRoot"), "session_id": native.get("sessionId"),
            "tool_name": native.get("toolName"), "tool_input": native.get("toolInput"),
            "agent_id": native.get("agentId"),
        }
    else:
        payload = native.copy()
        if client == "cursor":
            payload["session_id"] = native.get("conversation_id", native.get("session_id"))

    roots = payload.get("workspace_roots")
    if not payload.get("cwd") and isinstance(roots, list) and len(roots) == 1:
        payload["cwd"] = roots[0]
    if payload.get("agent_id") is None and "subagent_id" in payload:
        payload["agent_id"] = payload["subagent_id"]
    payload["_native_event"] = event
    payload["hook_event_name"] = ALIASES.get(client, {}).get(event, event) if isinstance(event, str) else None
    return payload


def _event_id() -> str:
    # Keep the uuid module and its platform probes off the edit path.
    raw = bytearray(os.urandom(16))
    raw[6] = (raw[6] & 0x0F) | 0x40
    raw[8] = (raw[8] & 0x3F) | 0x80
    value = raw.hex()
    return f"{value[:8]}-{value[8:12]}-{value[12:16]}-{value[16:20]}-{value[20:]}"


def _path(value: object) -> bool:
    return isinstance(value, str) and bool(value) and "\x00" not in value


def event_envelope(client: str, payload: dict, *, targets: tuple[str, ...] | None = None) -> dict | None:
    """Project a normalized hook event onto an allowlist without retaining raw arguments."""
    if not isinstance(client, str) or client not in CAPABILITIES or not isinstance(payload, dict):
        return None
    name = payload.get("hook_event_name")
    native = payload.get("_native_event", name)
    if (not isinstance(name, str) or name not in KINDS or not isinstance(native, str)
            or ALIASES.get(client, {}).get(native, native) != name):
        return None
    cwd = payload.get("cwd")
    if not _path(cwd) or not os.path.isabs(cwd):
        return None
    session = payload.get("session_id")
    child = payload.get("agent_id")
    parent = payload.get("parent_agent_id")
    prompt = payload.get("prompt_id", payload.get("turn_id"))
    if not session or payload.get("parent_unknown") or (payload.get("is_subagent") and not child):
        return None
    for value in (session, child, parent, prompt):
        if value is not None and (not isinstance(value, str) or not _ID.fullmatch(value)):
            return None
    if name in ("SubagentStart", "SubagentStop") and (not child or child == session):
        return None
    pid = payload.get("pid")
    if pid is not None and (type(pid) is not int or pid < 1):
        return None
    version = payload.get("client_version")
    if version is not None and (not isinstance(version, str) or not _VERSION.fullmatch(version)):
        return None
    event = {
        "v": 1, "id": _event_id(), "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "client": client, "client_version": version, "source": "hook", "kind": KINDS[name],
        "session": {"native_id": session, "execution_id": child or session, "parent_id": parent,
                    "prompt_id": prompt, "pid": pid},
        "cwd": cwd, "native": {"event": native},
    }
    if name in ("PreToolUse", "PostToolUse"):
        tool = payload.get("tool_name")
        if not isinstance(tool, str) or not _TOOL.fullmatch(tool):
            return None
        if targets is not None and (not isinstance(targets, tuple) or not all(_path(t) for t in targets)):
            return None
        # Preserve symlink/.. semantics for the authorization layer.
        event["tool"] = {"name": tool, "targets": [os.path.join(cwd, t) for t in targets or ()]}
    path = payload.get("transcript_path")
    if client in TRANSCRIPTS and _path(path) and os.path.isabs(path):
        event["transcript"] = {"format": TRANSCRIPTS[client], "path": path}
    return event
