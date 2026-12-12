"""Claude-session claims and their attachment to PM sessions.

Claims live in data_dir()/claims, one file per Claude session id; which claims
are attached to a project lives in data_dir()/projects/. Every mutation runs
under one exclusive flock on data_dir()/.lock, and state-file writes go through
state.update. Public mutators take the lock; the `_..._locked` helpers assume it
is held. Readers take no lock: every file is replaced atomically.
"""

import os
import re
import time
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pmflow import errors, lifecycle, state
from pmflow.paths import data_dir, project_key
from pmflow.resolve import Resolution

LOCK_TIMEOUT = 2.0  # a stalled lock holder must not hang SessionStart
NO_PID_GRACE = timedelta(hours=24)
DONE_KEEP = timedelta(days=30)


LockBusy = state.LockBusy  # the plugin data lock and the per-project state lock share one exception


@contextmanager
def _locked():
    fd = os.open(data_dir() / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        state.flock_exclusive(fd, LOCK_TIMEOUT, "pm-flow data lock")
        yield
    finally:
        os.close(fd)


def _path(*parts: str, create: bool = False) -> Path:
    path = data_dir().joinpath(*parts)
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def _claim_path(session_id: str, done: bool = False, create: bool = False) -> Path:
    name = re.sub(r"[^\w.-]", "_", session_id) + ".json"
    folder = ("claims", "done") if done else ("claims",)
    return _path(*folder, create=create) / name


def _attached_path(project_dir: Path, create: bool = False) -> Path:
    return _path("projects", create=create) / f"{project_key(project_dir)}.json"


def attached(project_dir: Path) -> list[str]:
    return (state.read_dict(_attached_path(Path(project_dir))) or {}).get("attached", [])


def _set_attached(project_dir: Path, ids: list[str]) -> None:
    state.write_json(_attached_path(project_dir, create=True), {"attached": ids})


def pid_from_env() -> int | None:
    raw = os.environ.get("CLAUDE_PID", "")
    pid = int(raw) if raw.isdigit() else None
    return pid if pid and pid > 1 else None


def _pid_start(pid: int) -> str | None:
    """Field 22 of /proc/<pid>/stat: the process start time, which tells a pid's reuse."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return stat[stat.rindex(")") + 2:].split()[19]
    except (OSError, ValueError, IndexError):
        return None


def alive(pid: int | None, start: str | None = None) -> bool:
    """True when pid is a live claude process (and, when `start` is known, the same one)."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False  # hand-edited claims can hold anything
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            if b"claude" not in f.read():
                return False
    except OSError:
        return True  # no /proc: the signal check is all we have
    current = _pid_start(pid)
    return start is None or current is None or current == start


def claim_alive(claim: dict) -> bool:
    pid = claim.get("claude_pid")
    if pid is not None:
        return alive(pid, claim.get("claude_pid_start"))
    # Without a pid liveness is unknowable, so the claim lives only while it keeps being seen.
    seen = lifecycle.parse_iso(claim.get("last_seen") or claim.get("started_at"))
    return seen is not None and datetime.now(timezone.utc) - seen <= NO_PID_GRACE


def live_others(project_dir: Path, session_id: str | None = None) -> list[str]:
    """Attached claims, other than session_id, whose Claude session is still alive."""
    out = []
    for other in attached(project_dir):
        c = state.read_dict(_claim_path(other)) if other != session_id else None
        if c and claim_alive(c):
            out.append(other)
    return out


def _new_claim(session_id: str) -> dict:
    now = lifecycle.now_iso()
    return {
        "session_id": session_id,
        "claude_pid": None,
        "claude_pid_start": None,
        "cwd": None,
        "transcript_path": None,
        "candidate": None,
        "repo_root": None,
        "bound": None,
        "started_at": now,
        "last_seen": now,
    }


def _write_claim(c: dict) -> None:
    state.write_json(_claim_path(c["session_id"], create=True), c)


def get_claim(session_id: str, include_done: bool = False) -> dict | None:
    found = state.read_dict(_claim_path(session_id))
    if found is None and include_done:
        found = state.read_dict(_claim_path(session_id, done=True))
    return found


def is_ended(session_id: str) -> bool:
    """True once the claim was moved to claims/done (and no newer claim replaced it)."""
    return _claim_path(session_id, done=True).exists() and not _claim_path(session_id).exists()


def claim(session_id: str, claude_pid: int | None, cwd: str | None, transcript_path: str | None) -> dict:
    """Create or refresh a claim; None arguments never overwrite what is stored."""
    with _locked():
        c = state.read_dict(_claim_path(session_id)) or _new_claim(session_id)
        for key, value in (("claude_pid", claude_pid), ("cwd", cwd), ("transcript_path", transcript_path)):
            if value is not None:
                c[key] = value
        if claude_pid is not None:
            c["claude_pid_start"] = _pid_start(claude_pid)
        c["last_seen"] = lifecycle.now_iso()
        _write_claim(c)
        return c


def touch(session_id: str) -> None:
    with _locked():
        c = state.read_dict(_claim_path(session_id))
        if c:
            c["last_seen"] = lifecycle.now_iso()
            _write_claim(c)


def set_candidate(session_id: str, resolution: Resolution) -> None:
    with _locked():
        c = state.read_dict(_claim_path(session_id))
        if c is None:
            return
        c["candidate"] = str(resolution.project_dir) if resolution.project_dir else None
        c["repo_root"] = resolution.repo_root
        _write_claim(c)


def _notify(callback: Callable[[dict], None] | None, claims: list[dict], where: str) -> None:
    """Call `callback` for each claim after the data lock is released; its errors are recorded, never raised."""
    if not callback:
        return
    for c in claims:
        try:
            callback(c)
        except Exception as e:
            errors.record(where, e, context=f"claim={c['session_id']} project={c.get('bound')}")


def bind(session_id: str, project_dir: Path, focus: str,
         on_ended: Callable[[dict], None] | None = None) -> str:
    """Attach this Claude session to the project's PM session.

    Returns one of:
      opened    a PM session was opened. This includes closing an orphaned one whose
                attached claims are all dead (auto-close) before opening.
      attached  a PM session was open with another live claim; this one joined it.
      already   this claim was already attached to the open session; nothing changed.
      reopened  this claim was attached, but its PM session had been closed meanwhile
                (by another path); a new one was opened.
    Binding a claim that is bound to a different project first detaches it there, which
    closes that project's PM session if this was its last live claim.
    `on_ended` is called for each dead claim whose orphaned session this bind auto-closed (and
    whose claim it ended), with `ended_at` set to its last sign of life, so the caller can queue
    the follow-up work the sweep would otherwise have done.
    """
    project_dir = Path(project_dir).resolve()
    with _locked():
        c = state.read_dict(_claim_path(session_id)) or _new_claim(session_id)
        if c.get("bound") not in (None, str(project_dir)):
            _detach_locked(session_id, "Session ended", None, None, end_claim=False)
            c = state.read_dict(_claim_path(session_id)) or c

        was_attached = c.get("bound") == str(project_dir) and session_id in attached(project_dir)
        result = "opened"
        dead: list[dict] = []
        with state.update(project_dir) as data:
            if data.get("current_session") is not None:
                if was_attached:
                    result = "already"
                    raise state.Skip
                if live_others(project_dir, session_id):
                    result = "attached"
                    raise state.Skip
                for other in attached(project_dir):
                    orphan = state.read_dict(_claim_path(other)) if other != session_id else None
                    if orphan:
                        orphan.setdefault("session_id", other)
                        dead.append(orphan)
                lifecycle.auto_close(data, ended_at=max((_swept_end(c) for c in dead), default=None))
            elif was_attached:
                result = "reopened"
            lifecycle.open_session(data, focus, lifecycle.now_iso())

        for orphan in dead:
            end = _swept_end(orphan)
            _end_claim(orphan)  # its session was just closed; sweeping it later would find nothing
            orphan["ended_at"] = end
        gone = {o["session_id"] for o in dead}
        ids = [i for i in attached(project_dir) if i not in gone]
        if session_id not in ids:
            ids.append(session_id)
        _set_attached(project_dir, ids)
        c["bound"] = str(project_dir)
        _write_claim(c)
    _notify(on_ended, dead, "bind.on_ended")
    return result


def record_commit(session_id: str) -> None:
    with _locked():
        c = state.read_dict(_claim_path(session_id))
        if not c or not c.get("bound"):
            return
        with state.update(Path(c["bound"])) as data:
            cs = data.get("current_session")
            if not cs:
                raise state.Skip
            if isinstance(cs.get("commits"), int):
                cs["commits"] += 1
            elif isinstance(cs.get("commits"), list):
                cs["commits"].append({"source": "hook"})  # legacy list shape: keep the count moving
            else:
                raise state.Skip


def set_pr(session_id: str, url: str) -> None:
    with _locked():
        c = state.read_dict(_claim_path(session_id))
        if not c or not c.get("bound"):
            return
        with state.update(Path(c["bound"])) as data:
            if not isinstance(data.get("links"), dict):
                data["links"] = {}
            data["links"]["pr"] = url


def _end_claim(c: dict) -> None:
    c["ended_at"] = lifecycle.now_iso()
    state.write_json(_claim_path(c["session_id"], done=True, create=True), c)
    try:
        _claim_path(c["session_id"]).unlink()
    except FileNotFoundError:
        pass


def _detach_locked(session_id, summary, commits, todos, end_claim=True, ended_at=None) -> tuple[str, dict]:
    c = state.read_dict(_claim_path(session_id))
    if not c or not c.get("bound"):
        return "unbound", {}
    project_dir = Path(c["bound"])
    others = live_others(project_dir, session_id)
    info = {"others": len(others)}
    result = "detached"
    if not others:
        try:
            with state.update(project_dir) as data:
                if data.get("current_session") is None:
                    raise state.Skip
                duration, n_commits, n_todos = lifecycle.close_session(
                    data, summary, commits, todos, ended_at=ended_at, inferred=ended_at is not None
                )
                info.update(duration=duration, commits=n_commits, todos=n_todos)
                result = "closed"
        except FileNotFoundError:
            pass  # the project is gone; there is nothing to close
        except Exception as e:
            # A bad state file must not keep this claim alive to fail again on every SessionStart.
            errors.record("detach", e, context=f"claim={session_id} project={project_dir}")
            info["error"] = f"{type(e).__name__}: {e}"
    _set_attached(project_dir, [i for i in attached(project_dir) if i != session_id])
    if end_claim:
        _end_claim(c)
        info["ended_claim"] = c
    else:
        c["bound"] = None
        _write_claim(c)
    return result, info


def detach(session_id: str, summary: str = "Session ended", commits: int | None = None,
           todos: int | None = None, on_ended: Callable[[dict], None] | None = None) -> str:
    """closed (last live claim, PM session closed), detached, or unbound (claim left as is)."""
    return detach_info(session_id, summary, commits, todos, on_ended)[0]


def detach_info(session_id: str, summary: str = "Session ended", commits: int | None = None,
                todos: int | None = None, on_ended: Callable[[dict], None] | None = None) -> tuple[str, dict]:
    """Detach a Claude session. When that ends its claim (closed or detached), `on_ended` gets the
    ended claim after the data lock is released, so a session ended by any path can be queued
    for journaling."""
    with _locked():
        result, info = _detach_locked(session_id, summary, commits, todos)
    if "ended_claim" in info:
        _notify(on_ended, [info.pop("ended_claim")], "detach.on_ended")
    return result, info


def _swept_end(c: dict) -> str:
    """Last sign of life: the later of last_seen and the transcript mtime, else when the claim began."""
    seen = [lifecycle.parse_iso(c.get("last_seen"))]
    try:
        seen.append(datetime.fromtimestamp(os.stat(c["transcript_path"]).st_mtime, timezone.utc))
    except (OSError, KeyError, TypeError):
        pass
    seen = [d for d in seen if d]
    end = max(seen) if seen else lifecycle.parse_iso(c.get("started_at"))
    return end.strftime("%Y-%m-%dT%H:%M:%SZ") if end else lifecycle.now_iso()


def _housekeeping() -> None:
    cutoff = time.time() - DONE_KEEP.total_seconds()
    for path in _path("claims", "done").glob("*.json"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
        except OSError:
            pass
    errors.trim()


def sweep(dry_run: bool = False, on_swept: Callable[[dict], None] | None = None) -> list[str]:
    """Close sessions of claims whose Claude process is gone; returns the project names closed.

    One bad claim is recorded and skipped, never allowed to fail the rest. `on_swept` is called
    with the claim of every swept claim that was bound or had a candidate project (never in a dry
    run), with `ended_at` set to its last sign of life. It runs after the claim is ended and the
    data lock is released, so it may queue follow-up work; its errors are recorded.
    """
    names: list[str] = []
    swept: list[dict] = []
    with _locked():
        for path in sorted(_path("claims").glob("*.json")):
            c = state.read_dict(path)
            if not c:
                continue
            c.setdefault("session_id", path.stem)
            sid, bound = c["session_id"], c.get("bound")
            try:
                if claim_alive(c):
                    continue
                name = Path(bound).name if bound else None
                if dry_run:
                    if name and name not in names:
                        names.append(name)
                else:
                    end = _swept_end(c)
                    if name:
                        result, _ = _detach_locked(
                            sid, "[swept] Claude session ended without SessionEnd", None, None, ended_at=end,
                        )
                        if result == "closed":
                            names.append(name)
                    else:
                        _end_claim(c)
                    c["ended_at"] = end
                    if bound or c.get("candidate"):
                        swept.append(c)
            except Exception as e:
                errors.record("sweep", e, context=f"claim={sid} project={bound}")
        if not dry_run:
            _housekeeping()
    _notify(on_swept, swept, "sweep.on_swept")
    return names


def claims_list() -> list[dict]:
    return [c for c in (state.read_dict(p) for p in sorted(_path("claims").glob("*.json"))) if c]
