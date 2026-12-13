"""The recursion guard and the opt-in native payload capture shared by both hooks.

Children we or other hooks spawn (journal runs, auto-title, config-drift review)
must not track themselves as PM sessions. They set a guard variable or a depth.

Capture is off unless PM_HOOK_CAPTURE_DIR names an absolute directory. The
repository is public, so a capture keeps identifier pseudonyms and paths and
redacts every other string: one real payload can become a test fixture without
leaking free text. Capture never changes the hook's output or exit status.

Identifiers become pseudonyms keyed by a random 32-byte .salt that the first
capture writes into the directory, so they correlate only within one capture
directory and low-entropy ids cannot be reversed by hashing. Path values that look
like URLs, carry @, ? or #, or contain a long token-like run are redacted. Kept
enum words contain no digits. Numeric identifiers are pseudonymized too. Never commit
.salt or .salt.*; commit only reviewed JSON captures. The path and enum rules are
heuristics, so a short secret in a path segment or a digit-free word can still pass
and every capture needs human review before it becomes a fixture.

Redaction depends on where a key sits. An output subtree (a tool response, a
result) has every string redacted. An input subtree (tool input, arguments) keeps
only paths. The rest of the envelope keeps path values, identifier pseudonyms, and
short enum words.
"""

import hashlib
import json
import os
import re
import stat
import time
from datetime import datetime, timezone

HEADLESS_VARS = ("PM_HEADLESS", "CLAUDE_AUTO_TITLE_INTERNAL", "CONFIG_DRIFT_REVIEW_CHILD")

_OUTPUT_KEYS = frozenset({"tool_response", "toolResponse", "result", "output", "response", "error"})
_INPUT_KEYS = frozenset({"tool_input", "toolInput", "input", "args", "arguments"})
_PATH_KEYS = frozenset({"cwd", "path", "paths", "file_path", "filePath", "notebook_path", "target_file",
                        "directory"})
_PATH_SUFFIXES = ("_path", "Path", "_paths", "Paths", "_roots", "Roots", "_dir", "Dir", "Directory")
_ENUM_KEYS = frozenset({
    "hook_event_name", "hookEventName", "event", "type", "kind", "name", "tool", "tool_name",
    "toolName", "source", "reason", "terminationReason", "permission_mode", "agent_type", "agentType",
})
_IDENTIFIER_SUFFIXES = ("_id", "Id", "ID", "_ids", "Ids", "IDs")
_UNSAFE_EVENT = re.compile(r"[^A-Za-z0-9_.-]")
_ENUM_VALUE = re.compile(r"[A-Za-z][A-Za-z_.:-]{0,63}")
_LONG_RUN = re.compile(r"[A-Za-z0-9]{20}")
_FILE_VALUE = re.compile(r"[A-Za-z0-9_.-]{1,64}\.[A-Za-z0-9]{1,8}")
_SAFE_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}")
MAX_ALLOWED_STRING = 256
SALT_NAME = ".salt"
SALT_SIZE = 32

OUTPUT, INPUT, ENVELOPE = "output", "input", "envelope"


def headless() -> bool:
    """True when this process is a child that must not track itself as a PM session."""
    if any(os.environ.get(var, "") not in ("", "0") for var in HEADLESS_VARS):
        return True
    try:
        return int(os.environ.get("PM_DEPTH") or 0) > 0
    except ValueError:
        return False


def _identifier_key(key: object) -> bool:
    return isinstance(key, str) and (key == "id" or key.endswith(_IDENTIFIER_SUFFIXES))


def _path_key(key: object) -> bool:
    return isinstance(key, str) and (key in _PATH_KEYS or key.endswith(_PATH_SUFFIXES))


def _valid_enum(value: object) -> bool:
    return isinstance(value, str) and bool(_ENUM_VALUE.fullmatch(value)) and not _LONG_RUN.search(value)


def _path_value_ok(value: str) -> bool:
    return (
        not any(char.isspace() for char in value)
        and not any(marker in value for marker in ("=", "://", "@", "?", "#"))
        and not _LONG_RUN.search(value)
        and ("/" in value or bool(_FILE_VALUE.fullmatch(value)))
    )


def _zone(key: object, zone: str) -> str:
    if isinstance(key, str):
        if key in _OUTPUT_KEYS:
            return OUTPUT
        if zone != OUTPUT and key in _INPUT_KEYS:
            return INPUT
    return zone


def _keep(key: object, value: str, zone: str, salt: bytes) -> str | None:
    """The kept string, or None to redact it."""
    if zone == OUTPUT or not isinstance(key, str):
        return None
    if _path_key(key):
        if len(value) > MAX_ALLOWED_STRING or not _path_value_ok(value):
            return None
        home = os.path.expanduser("~")
        if home and (value == home or value.startswith(home + os.sep)):
            value = "~" + value[len(home):]
        if home and home != os.sep:
            # Clients name per-project directories after the project path, so home also appears slugged.
            value = value.replace(re.sub(r"[^A-Za-z0-9]", "-", home), "-~")
        return value
    if zone == INPUT:
        return None
    if _identifier_key(key):
        import hmac

        digest = hmac.new(salt, value.encode("utf-8", "surrogatepass"), hashlib.sha256)
        return "id-" + digest.hexdigest()[:12]
    if key in _ENUM_KEYS and _valid_enum(value):
        return value
    return None


def _redact(value: object, salt: bytes, key: object = None, zone: str = ENVELOPE) -> object:
    if isinstance(value, dict):
        result = {}
        for index, (inner, item) in enumerate(value.items()):
            if isinstance(inner, str) and _SAFE_KEY.fullmatch(inner) and not _LONG_RUN.search(inner):
                result[inner] = _redact(item, salt, inner, _zone(inner, zone))
            else:
                result[f"<redacted key {index}>"] = _redact(item, salt, None, zone)
        return result
    if isinstance(value, list):
        return [_redact(item, salt, key, zone) for item in value]
    if isinstance(value, int) and not isinstance(value, bool) and zone == ENVELOPE and _identifier_key(key):
        return _keep(key, str(value), zone, salt)
    if isinstance(value, str):
        kept = _keep(key, value, zone, salt)
        if kept is None:
            return f"<redacted {len(value)} chars>"
        return kept
    return value


def _event(payload: dict) -> str:
    for key in ("hook_event_name", "hookEventName", "type"):
        value = payload.get(key)
        if _valid_enum(value):
            return _UNSAFE_EVENT.sub("_", value)[:64]
    return "unknown"


def _read_salt(path: str) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("capture salt is not a private regular file")
        salt = handle.read(SALT_SIZE + 1)
    if len(salt) != SALT_SIZE:
        raise ValueError("capture salt has the wrong size")
    return salt


def _load_salt(directory: str) -> bytes:
    """The directory's salt, created atomically by the first capture."""
    path = os.path.join(directory, SALT_NAME)
    try:
        return _read_salt(path)
    except FileNotFoundError:
        import secrets

    temp = os.path.join(directory, f"{SALT_NAME}.{time.time_ns()}-{os.getpid()}")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(secrets.token_bytes(SALT_SIZE))
        try:
            os.link(temp, path)
        except FileExistsError:
            pass
    finally:
        os.unlink(temp)
    return _read_salt(path)


def capture(client: str, payload: object, *, entry: str) -> None:
    """Write one redacted copy of a native payload when PM_HOOK_CAPTURE_DIR is set."""
    directory = os.environ.get("PM_HOOK_CAPTURE_DIR")
    if not directory or not os.path.isabs(directory) or not isinstance(payload, dict):
        return
    try:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        salt = _load_salt(directory)
        record = {
            "client": client,
            "entry": entry,
            "captured_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "payload": _redact(payload, salt),
        }
        data = json.dumps(record, indent=2, ensure_ascii=True, allow_nan=False).encode("ascii")
        name = f"{client}-{entry}-{_event(payload)}-{time.time_ns()}-{os.getpid()}.json"
        path = os.path.join(directory, name)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
        except Exception:
            os.unlink(path)
            raise
    except Exception:
        pass
