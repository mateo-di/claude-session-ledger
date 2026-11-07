"""Hook error log: failures are counted and shown in the digest, never raised."""

import json
import os
import tempfile
from datetime import datetime, timedelta, timezone

from pmflow.paths import data_dir

_FMT = "%Y-%m-%dT%H:%M:%SZ"
MAX_LINES = 1000
KEEP_LINES = 500


def _open_append(path):
    # O_NOFOLLOW: the log must not be redirected through a planted symlink.
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    return os.fdopen(fd, "a")


def record(where: str, exc: BaseException, context: str | None = None) -> None:
    try:
        entry = {
            "t": datetime.now(timezone.utc).strftime(_FMT),
            "where": where,
            "type": type(exc).__name__,
            "msg": str(exc)[:500],
        }
        if context:
            entry["context"] = context[:500]
        with _open_append(data_dir() / "errors.jsonl") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


def count_since(hours: float = 24) -> int:
    try:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        with open(data_dir() / "errors.jsonl") as f:
            tail = f.readlines()[-KEEP_LINES:]
        count = 0
        for line in tail:
            try:
                t = datetime.strptime(json.loads(line)["t"], _FMT).replace(tzinfo=timezone.utc)
            except (ValueError, KeyError, TypeError):
                continue
            if t >= cutoff:
                count += 1
        return count
    except Exception:
        return 0


def trim() -> None:
    """Keep the last KEEP_LINES lines once the log passes MAX_LINES."""
    path = data_dir() / "errors.jsonl"
    try:
        with open(path) as f:
            lines = f.readlines()
    except OSError:
        return
    if len(lines) <= MAX_LINES:
        return
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="errors.", suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        f.writelines(lines[-KEEP_LINES:])
    os.replace(tmp, path)
