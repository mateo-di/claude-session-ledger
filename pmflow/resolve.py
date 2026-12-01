"""Map a working directory to a PM project."""

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from pmflow import state
from pmflow.gitutil import common_dir, git, public_url, read_common_dir, remote_key, remote_keys, run_git
from pmflow.paths import SKIP_DIRS, data_dir, projects_roots

INACTIVE = {"completed", "complete", "archived"}
INDEX_VERSION = 2  # bump when an entry gains a field: cached entries are otherwise reused by mtime
TICKET_DIGITS = re.compile(r"\d{5,}")
BRANCH_TICKET = re.compile(r"(?<![A-Za-z0-9])sc-(\d{5,})", re.IGNORECASE)


@dataclass
class Resolution:
    project_dir: Path | None = None
    reason: str = ""
    ambiguous: list[Path] = field(default_factory=list)
    repo_root: str | None = None
    defaults: list[Path] = field(default_factory=list)  # of `ambiguous`, those marked repo default


def _health_status(data: dict) -> str:
    status = (data.get("health") or {}).get("status")
    return status if isinstance(status, str) else "active"


def _status(pm_path: Path) -> str:
    try:
        return _health_status(state.read_json(pm_path))
    except (OSError, ValueError, AttributeError):
        return "active"


def ticket_numbers(value) -> list[str]:
    """Digit groups of 5+ digits: `100001`, `SC-100003, SC-100004` and URLs all work; `TBD` gives none."""
    return TICKET_DIGITS.findall(str(value or ""))


def _entry(pm_path: Path, mtime: int, previous: dict | None) -> dict:
    try:
        data = state.read_json(pm_path)
        links = data.get("links") or {}
        source, repository = links.get("source"), links.get("repository")
        return {
            "mtime": mtime,
            "status": _health_status(data),
            "tickets": ticket_numbers(links.get("ticket")),
            "source": source if isinstance(source, str) else None,
            "repository": public_url(repository) if isinstance(repository, str) else None,
            "repo_default": links.get("repo_default") is True,
        }
    except (OSError, ValueError, AttributeError):
        # A file broken by a hand edit keeps what it said, or a project sharing its repo would win
        # meanwhile; the old mtime has it read again next time.
        return previous or {"mtime": mtime, "status": "active", "tickets": []}


def index() -> dict[str, dict]:
    """Every project's status, tickets and repo links, cached in data_dir()/index.json and
    refreshed by mtime."""
    path = data_dir() / "index.json"
    project_roots = projects_roots()
    roots = [str(r) for r in project_roots]
    try:
        cached = json.loads(path.read_text())
        current = cached.get("version") == INDEX_VERSION and cached.get("roots") == roots
        old = cached["entries"] if current else {}
    except (OSError, ValueError, KeyError, TypeError):
        old = {}

    entries: dict[str, dict] = {}
    seen: set[str] = set()  # realpaths: a symlink must not make one project two
    for root in project_roots:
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
            real = os.path.realpath(child)
            if real in seen or (child / "MIGRATED_TO.md").exists():
                continue
            seen.add(real)
            cached_entry = old.get(str(child))
            entries[str(child)] = (
                cached_entry if cached_entry and cached_entry.get("mtime") == mtime
                else _entry(pm_path, mtime, cached_entry)
            )

    if entries != old:
        try:
            state.write_json(path, {"version": INDEX_VERSION, "roots": roots, "entries": entries})
        except OSError:
            pass
    return entries


def branch_ticket(branch: str | None) -> str | None:
    m = BRANCH_TICKET.search(branch or "")
    return m.group(1) if m else None


def active_projects() -> dict[str, dict]:
    """The index entries of the projects a directory can resolve to."""
    return {p: e for p, e in index().items() if e.get("status") not in INACTIVE}


def projects_for_ticket(ticket: str, active: dict[str, dict] | None = None) -> list[Path]:
    """Active projects whose links.ticket mentions the ticket number; `active` is an
    `active_projects()` the caller already has."""
    if active is None:
        active = active_projects()
    return [Path(p) for p, e in active.items() if ticket in e.get("tickets", [])]


def linking(repo_dir: str, links: dict) -> list:
    """The keys of `links` ({key: a project's links}) that name the repo of the work tree at
    `repo_dir`: `source` shares its git common dir, or `repository` names one of its remotes.
    Empty when git cannot tell either: matches of one kind alone could single out a wrong project."""
    sources, repositories = {}, {}
    for key, link in links.items():
        source = link.get("source")
        if isinstance(source, str) and "\0" not in source:
            source = os.path.expanduser(source)
            common = read_common_dir(source) if os.path.isabs(source) else None
            if common:
                sources[key] = common
        repository = remote_key(link.get("repository"))
        if repository:
            repositories[key] = repository

    mine = common_dir(repo_dir) if sources else None
    remotes = remote_keys(repo_dir) if repositories else set()
    if (sources and mine is None) or remotes is None:
        return []
    return [key for key in links if (mine and sources.get(key) == mine) or repositories.get(key) in remotes]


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

    unresolved = "no project"
    if repo_root:
        head = run_git(real, "rev-parse", "--abbrev-ref", "HEAD")
        if head is None:  # the branch may name a ticket, which would outrank a repo link
            return Resolution(None, "git did not answer", [], repo_root)
        ticket = branch_ticket(head.stdout.strip() if head.returncode == 0 else None)
        active = active_projects()
        if ticket:
            matches = projects_for_ticket(ticket, active)
            if len(matches) == 1:
                return Resolution(matches[0], f"branch ticket sc-{ticket}", [], repo_root)
            if matches:
                return Resolution(None, f"ambiguous branch ticket sc-{ticket}", matches, repo_root)
            unresolved = f"no active project for sc-{ticket}"

        matches = linking(real, active)
        if len(matches) == 1:
            return Resolution(Path(matches[0]), "repository link", [], repo_root)
        if matches:
            defaults = [Path(p) for p in matches if active[p].get("repo_default")]
            if len(defaults) == 1:
                return Resolution(defaults[0], "repository link (repo default)", [], repo_root)
            return Resolution(None, "ambiguous repository link", [Path(p) for p in matches], repo_root, defaults)

    return Resolution(None, unresolved, [], repo_root)
