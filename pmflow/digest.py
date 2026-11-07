"""The SessionStart digest: a few plain lines, empty when there is nothing to say."""

import statistics
from datetime import datetime, timezone
from pathlib import Path

from pmflow import errors, journal, sessions, state
from pmflow.lifecycle import parse_iso
from pmflow.resolve import Resolution

MAX_CHARS = 2500
# Whole lines are capped as well as fields, so one runaway list (swept or ambiguous
# names) cannot push the lines after it out of the budget.
MAX_LINE = 400
MAX_FIELD = 200


def clean(value, limit: int = MAX_FIELD) -> str:
    """One printable line: the digest is injected into the model's context, and project files
    are writable by anyone, so a field must never be able to start a line of its own."""
    text = "".join(ch if ch.isprintable() else " " for ch in str(value))
    return " ".join(text.split())[:limit]


def _history(data: dict) -> list[dict]:
    return [e for e in (data.get("sessions_history") or []) if isinstance(e, dict)]


def _idle(data: dict) -> str | None:
    dates = sorted(d for d in (parse_iso(e.get("date")) for e in _history(data)) if d)
    if len(dates) < 3:
        return None
    gaps = [(b - a).total_seconds() / 86400 for a, b in zip(dates, dates[1:])]
    last = parse_iso((data.get("stats") or {}).get("last_activity")) or dates[-1]
    idle = (datetime.now(timezone.utc) - last).total_seconds() / 86400
    return f"Idle {max(0, round(idle))} d (usual gap {round(statistics.median(gaps))} d)"


def _project_lines(session_id: str, project_dir: Path) -> list[str]:
    data = state.read_json(project_dir / ".pm-state.json")
    current = data.get("current_session")
    if not current:
        session = "none"
    elif session_id in sessions.attached(project_dir) and sessions.live_others(project_dir, session_id):
        session = "attached"
    else:
        session = "open"
    status = (data.get("health") or {}).get("status") or "active"
    lines = [f"pm-flow: {clean(project_dir.name)} ({clean(status)}) — session {session}"]

    history = _history(data)
    focus = (current or {}).get("focus") or (history[-1].get("focus") if history else None)
    if focus:
        lines.append(f"Focus: {clean(focus)}")

    links = data.get("links") or {}
    parts = [f"{k} {clean(links[k])}" for k in ("ticket", "pr") if links.get(k)]
    if parts:
        lines.append("Links: " + ", ".join(parts))

    idle = _idle(data)
    if idle:
        lines.append(idle)
    return lines


def build(session_id: str, resolution: Resolution, swept: list[str]) -> str:
    lines: list[str] = []
    if resolution.project_dir:
        lines += _project_lines(session_id, resolution.project_dir)
    n_errors = errors.count_since(24)
    if n_errors:
        lines.append(f"Hook errors (24h): {n_errors}")
    failed = journal.failed_count()
    if failed:
        lines.append(f"Journal: {failed} failed job(s) (pm journal status)")
    waiting = len(journal.status()["queued"]) if journal.capped() else 0
    if waiting:
        lines.append(f"Journal: daily budget reached, {waiting} job(s) waiting (pm journal status)")
    if resolution.ambiguous:
        lines.append("Ambiguous project: " + ", ".join(clean(p.name) for p in resolution.ambiguous))
    if swept:
        lines.append("Swept: " + ", ".join(clean(name) for name in swept))

    text = "\n".join(line[:MAX_LINE] for line in lines)
    return text[:MAX_CHARS]
