"""Map a working directory to a PM project."""

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from pmflow import state
from pmflow.gitutil import git
from pmflow.paths import SKIP_DIRS, data_dir, projects_roots

INACTIVE = {"completed", "complete", "archived"}
TICKET_DIGITS = re.compile(r"\d{5,}")
BRANCH_TICKET = re.compile(r"(?<![A-Za-z0-9])sc-(\d{5,})", re.IGNORECASE)


@dataclass
class Resolution:
    project_dir: Path | None = None
    reason: str = ""
    ambiguous: list[Path] = field(default_factory=list)
    repo_root: str | None = None


def _status(pm_path: Path) -> str | None:
    try:
        return (state.read_json(pm_path).get("health") or {}).get("status", "active")
    except (OSError, ValueError, AttributeError):
        return "active"


def ticket_numbers(value) -> list[str]:
    """Digit groups of 5+ digits: `100001`, `SC-100003, SC-100004` and URLs all work; `TBD` gives none."""
    return TICKET_DIGITS.findall(str(value or ""))


def _entry(pm_path: Path, mtime: int) -> dict:
    try:
        data = state.read_json(pm_path)
        return {
            "mtime": mtime,
            "status": (data.get("health") or {}).get("status", "active"),
            "tickets": ticket_numbers((data.get("links") or {}).get("ticket")),
        }
    except (OSError, ValueError, AttributeError):
        return {"mtime": mtime, "status": "active", "tickets": []}


def index() -> dict[str, dict]:
    """Every project's status and tickets, cached in data_dir()/index.json and refreshed by mtime."""
    path = data_dir() / "index.json"
    roots = [str(r) for r in projects_roots()]
    try:
        cached = json.loads(path.read_text())
        old = cached["entries"] if cached.get("roots") == roots else {}
    except (OSError, ValueError, KeyError, TypeError):
        old = {}

    entries: dict[str, dict] = {}
    for root in projects_roots():
        if not root.is_dir():
            continue
        for child in sorted(root.iterdir()):
            if not child.is_dir() or child.name in SKIP_DIRS or child.name.startswith("."):
                continue
            pm_path = child / ".pm-state.json"
            try:
                mtime = pm_path.stat().st_mtime_ns
            except OSError:
                continue
            if (child / "MIGRATED_TO.md").exists():
                continue
            cached_entry = old.get(str(child))
            entries[str(child)] = (
                cached_entry if cached_entry and cached_entry.get("mtime") == mtime else _entry(pm_path, mtime)
            )

    if entries != old:
        try:
            state.write_json(path, {"roots": roots, "entries": entries})
        except OSError:
            pass
    return entries


def branch_ticket(branch: str | None) -> str | None:
    m = BRANCH_TICKET.search(branch or "")
    return m.group(1) if m else None


def projects_for_ticket(ticket: str) -> list[Path]:
    """Active projects whose links.ticket mentions the ticket number."""
    return [
        Path(p) for p, e in index().items()
        if e.get("status") not in INACTIVE and ticket in e.get("tickets", [])
    ]


def resolve(cwd: str) -> Resolution:
    real = os.path.realpath(cwd)
    repo_root = git(real, "rev-parse", "--show-toplevel") if os.path.isdir(real) else None

    roots = [Path(os.path.realpath(r)) for r in projects_roots()]
    here = Path(real)
    for cand in [here, *here.parents]:
        if not any(r in cand.parents for r in roots):
            break
        if cand.name in SKIP_DIRS or cand.name.startswith(".") or not (cand / ".pm-state.json").is_file():
            continue
        if _status(cand / ".pm-state.json") in INACTIVE:
            return Resolution(None, f"inactive: {cand.name}", [], repo_root)
        return Resolution(cand, "nearest .pm-state.json", [], repo_root)

    if repo_root:
        branch = git(real, "rev-parse", "--abbrev-ref", "HEAD")
        ticket = branch_ticket(branch)
        if ticket:
            matches = projects_for_ticket(ticket)
            if len(matches) == 1:
                return Resolution(matches[0], f"branch ticket sc-{ticket}", [], repo_root)
            if matches:
                return Resolution(None, f"ambiguous branch ticket sc-{ticket}", matches, repo_root)
            return Resolution(None, f"no active project for sc-{ticket}", [], repo_root)

    return Resolution(None, "no project", [], repo_root)
