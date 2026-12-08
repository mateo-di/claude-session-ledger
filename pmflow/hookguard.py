"""The recursion guard and the opt-in native payload capture shared by both hooks.

Children we or other hooks spawn (journal runs, auto-title, config-drift review)
must not track themselves as PM sessions. They set a guard variable or a depth.

Capture is off unless PM_HOOK_CAPTURE_DIR names an absolute directory. The
repository is public, so a capture keeps identifiers and paths and redacts every
other string: one real payload can become a test fixture without leaking free
text. Capture never changes the hook's output or exit status.
"""

import json
import os
import re
import time
from datetime import datetime, timezone

HEADLESS_VARS = ("PM_HEADLESS", "CLAUDE_AUTO_TITLE_INTERNAL", "CONFIG_DRIFT_REVIEW_CHILD")

_ALLOWED_KEYS = frozenset({
    "hook_event_name", "hookEventName", "event", "type", "kind", "name", "tool", "tool_name",
    "toolName", "source", "reason", "terminationReason", "status", "model", "permission_mode",
    "agent_type", "agentType", "version", "matcher", "trigger", "cwd", "target_file", "id",
})
_ALLOWED_SUFFIXES = ("_roots", "Roots", "_dir", "Dir", "directory", "Directory")
_ID_SUFFIX = re.compile(r"(_id|Id|ID|_ids|Ids|IDs)$")
_UNSAFE_EVENT = re.compile(r"[^A-Za-z0-9_.-]")
MAX_ALLOWED_STRING = 256


def headless() -> bool:
    """True when this process is a child that must not track itself as a PM session."""
    if any(os.environ.get(var, "") not in ("", "0") for var in HEADLESS_VARS):
        return True
    try:
        return int(os.environ.get("PM_DEPTH") or 0) > 0
    except ValueError:
        return False


def _allowed_key(key: object) -> bool:
    return isinstance(key, str) and (
        key in _ALLOWED_KEYS
        or bool(_ID_SUFFIX.search(key))
        or "path" in key
        or "Path" in key
        or key.endswith(_ALLOWED_SUFFIXES)
    )


def _redact(value: object, key: object = None) -> object:
    if isinstance(value, dict):
        return {inner: _redact(item, inner) for inner, item in value.items()}
    if isinstance(value, list):
        return [_redact(item, key) for item in value]
    if isinstance(value, str):
        if _allowed_key(key) and len(value) <= MAX_ALLOWED_STRING:
            return value
        return f"<redacted {len(value)} chars>"
    return value


def _event(payload: dict) -> str:
    for key in ("hook_event_name", "hookEventName", "type"):
        value = payload.get(key)
        if isinstance(value, str):
            return _UNSAFE_EVENT.sub("_", value)[:64]
    return "unknown"


def capture(client: str, payload: object, *, entry: str) -> None:
    """Write one redacted copy of a native payload when PM_HOOK_CAPTURE_DIR is set."""
    directory = os.environ.get("PM_HOOK_CAPTURE_DIR")
    if not directory or not os.path.isabs(directory) or not isinstance(payload, dict):
        return
    try:
        record = {
            "client": client,
            "entry": entry,
            "captured_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "payload": _redact(payload),
        }
        text = json.dumps(record, indent=2, ensure_ascii=False)
        name = f"{client}-{entry}-{_event(payload)}-{time.time_ns()}-{os.getpid()}.json"
        os.makedirs(directory, mode=0o700, exist_ok=True)
        fd = os.open(os.path.join(directory, name),
                     os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
    except (OSError, TypeError, ValueError):
        pass
