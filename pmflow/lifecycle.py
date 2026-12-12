"""The one place a PM session is opened or closed in .pm-state.json.

Every close path (session-end, auto-close, abandoned, swept) goes through
close_session, so counters, durations and last_activity are computed the same way.
"""

import sys
from datetime import datetime, timedelta, timezone


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def count(value) -> int:
    """A session counter is an int, or a list of items (real files store commits that way)."""
    if isinstance(value, list):
        return len(value)
    return value if isinstance(value, int) else 0


def session_details(current: dict) -> dict:
    """Extra history keys that keep list-shaped session data instead of dropping it."""
    details = {}
    if isinstance(current.get("commits"), list):
        details["commit_details"] = current["commits"]
    if isinstance(current.get("decisions"), list) and current["decisions"]:
        details["decisions"] = current["decisions"]
    return details


def open_session(data: dict, focus, now: str) -> dict:
    """Start current_session and bump stats; returns the stats dict."""
    data["current_session"] = {
        "started": now,
        "focus": focus,
        "completed_todos": 0,
        "commits": 0,
        "decisions": [],
    }
    stats = data.setdefault("stats", {})
    stats["total_sessions"] = stats.get("total_sessions", 0) + 1
    stats["last_activity"] = now
    return stats


def close_session(data: dict, summary: str, commits=None, todos=None,
                  ended_at: str | None = None, abandoned: bool = False, *, inferred: bool = False) -> tuple[int, int, int]:
    """Close current_session into history; returns (duration, commits, todos).

    An inferred span over a day is evidence of elapsed time only. An abandoned
    close counts no time and leaves last_activity alone.
    """
    current = data["current_session"]
    ended = ended_at or now_iso()
    started = current.get("started")

    duration = 0
    details = session_details(current)
    start_dt, end_dt = parse_iso(started), parse_iso(ended)
    if start_dt and end_dt and end_dt < start_dt:
        ended, end_dt = started, start_dt  # a close never predates its start
    if not abandoned and start_dt and end_dt:
        elapsed = end_dt - start_dt
        minutes = elapsed // timedelta(minutes=1)
        if inferred and elapsed > timedelta(days=1):
            details["inferred_elapsed_minutes"] = minutes
        else:
            duration = minutes

    commits = commits if commits is not None else count(current.get("commits"))
    todos = todos if todos is not None else count(current.get("completed_todos"))

    entry = {
        "date": started if (abandoned or started) else ended,
        "focus": current.get("focus"),
        "duration_minutes": duration,
        "commits": commits,
        "completed_todos": todos,
        "summary": summary,
        **details,
    }
    data.setdefault("sessions_history", []).append(entry)

    stats = data.setdefault("stats", {})
    stats["total_time_minutes"] = stats.get("total_time_minutes", 0) + duration
    stats["total_commits"] = stats.get("total_commits", 0) + commits
    if not abandoned:
        stats["last_activity"] = ended

    data["current_session"] = None
    return duration, commits, todos


def auto_close(data: dict, ended_at: str | None = None) -> None:
    """Close an orphaned session found when a new one starts."""
    current = data.get("current_session")
    if current is None:
        return
    close_session(data, "[auto-closed] Session was not properly ended", ended_at=ended_at, inferred=True)
    print(f"WARN: Auto-closed previous session (started {current.get('started')})", file=sys.stderr)
