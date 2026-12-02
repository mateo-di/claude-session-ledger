"""Recognize git/gh events in a Bash command line and match them to a project."""

import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path

from pmflow import resolve, state
from pmflow.gitutil import git

SEPARATORS = set("&|;()")
ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
GH_VALUE_OPTS = {"-b", "--body", "-F", "--body-file", "-t", "--subject",
                 "--match-head-commit", "--author-email", "-R", "--repo"}
PR_URL = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/(\d+)")
WRAPPERS = {"env", "time", "then", "do", "rtk"}  # rtk: a PreToolUse hook may prefix commands with it
OPENERS = {"commit", "push", "pr_create"}
HEREDOC = re.compile(r"<<-?")


@dataclass
class Event:
    kind: str  # commit | push | pr_create | pr_merge
    repo_dir: str | None = None
    repo_slug: str | None = None
    pr_ref: str | None = None


def opens(kind: str) -> bool:
    """Does this kind of event count as work on the project (lazy open)?"""
    return kind in OPENERS


def _logical_lines(command: str) -> list[str]:
    """Split at newlines that are outside quotes (a quoted multi-line message stays one line)."""
    lines, cur, quote, i = [], [], None, 0
    while i < len(command):
        ch = command[i]
        if ch == "\\" and quote != "'" and i + 1 < len(command):
            if command[i + 1] == "\n":
                i += 2
                continue
            cur.append(command[i:i + 2])
            i += 2
            continue
        if quote:
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == "\n":
            lines.append("".join(cur))
            cur = []
            i += 1
            continue
        cur.append(ch)
        i += 1
    lines.append("".join(cur))
    return lines


def _tokenize(line: str) -> list[str]:
    lex = shlex.shlex(line, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    lex.commenters = ""
    return list(lex)


def _segments(command: str) -> list[list[str]]:
    segments: list[list[str]] = []
    heredoc_end = None
    for line in _logical_lines(command):
        if heredoc_end is not None:
            if line.strip() == heredoc_end:
                heredoc_end = None
            continue
        tokens = _tokenize(line)
        seg: list[str] = []
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            if HEREDOC.fullmatch(tok) and i + 1 < len(tokens):
                heredoc_end = tokens[i + 1]
            if tok and set(tok) <= SEPARATORS:
                segments.append(seg)
                seg = []
            elif "<" in tok or ">" in tok:
                if seg and seg[-1] in ("1", "2"):  # the fd in `2>&1`
                    seg.pop()
                i += 1  # the redirect target
            else:
                seg.append(tok)
            i += 1
        segments.append(seg)
    return [s for s in segments if s]


def parse_bash(command: str, cwd: str) -> list[Event]:
    try:
        segments = _segments(command)
    except ValueError:
        return []
    events = []
    for seg in segments:
        while seg and (seg[0] in WRAPPERS or ENV_ASSIGN.match(seg[0])):
            seg = seg[1:]
        if not seg:
            continue
        tool = os.path.basename(seg[0])
        if tool == "git":
            ev = _parse_git(seg[1:], cwd)
        elif tool == "gh":
            ev = _parse_gh(seg[1:], cwd)
        else:
            continue
        if ev:
            events.append(ev)
    return events


def _parse_git(args: list[str], cwd: str) -> Event | None:
    repo_dir = cwd
    i = 0
    while i < len(args):
        a = args[i]
        if a == "-C" and i + 1 < len(args):
            path = os.path.expandvars(os.path.expanduser(args[i + 1]))
            repo_dir = os.path.normpath(os.path.join(repo_dir, path))
            i += 2
        elif a == "-c" and i + 1 < len(args):
            i += 2
        elif a.startswith("-"):
            i += 1
        else:
            return Event(a, repo_dir) if a in ("commit", "push") else None
    return None


def _parse_gh(args: list[str], cwd: str) -> Event | None:
    slug = None
    positional: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-R", "--repo") and i + 1 < len(args):
            slug = args[i + 1]
            i += 2
        elif a.startswith("--repo="):
            slug = a.split("=", 1)[1]
            i += 1
        elif a in GH_VALUE_OPTS:
            i += 2
        elif a.startswith("-"):
            i += 1
        else:
            positional.append(a)
            i += 1
    if positional[:2] == ["pr", "create"]:
        return Event("pr_create", cwd, slug)
    if positional[:2] == ["pr", "merge"]:
        return Event("pr_merge", cwd, slug, positional[2] if len(positional) > 2 else None)
    return None


def pr_url_from(stdout: str, slug: str | None = None) -> str | None:
    """The last PR URL in stdout (the one a command prints last is its result); a URL of
    `slug`'s repo wins over others when a slug is given."""
    matches = list(PR_URL.finditer(stdout or ""))
    if slug:
        wanted = [m for m in matches if f"{m.group(1)}/{m.group(2)}".lower() == slug.lower()]
        matches = wanted or matches
    return matches[-1].group(0) if matches else None


def _slug(value: str | None) -> str | None:
    """owner/name from `owner/name`, an https URL or an ssh URL; None otherwise."""
    if not value:
        return None
    value = value.strip()
    m = re.search(r"github\.com[:/]([\w.-]+)/([\w.-]+?)(?:\.git)?(?:/|$)", value)
    if not m:
        m = re.fullmatch(r"([\w.-]+)/([\w.-]+?)(?:\.git)?", value)
    return f"{m.group(1)}/{m.group(2)}".lower() if m else None


def _origin_slug(repo_dir: str | None) -> str | None:
    return _slug(git(repo_dir, "remote", "get-url", "origin")) if repo_dir else None


def _under(path: str, parent: Path) -> bool:
    if not os.path.isdir(path):
        return False
    real = Path(os.path.realpath(path))
    return real == parent or parent in real.parents


def _links(project_dir: Path) -> dict:
    try:
        return state.read_json(Path(project_dir) / ".pm-state.json").get("links") or {}
    except (OSError, ValueError, AttributeError):
        return {}


def _pr_number(value) -> str | None:
    if isinstance(value, int):
        return str(value)
    m = re.search(r"/pull/(\d+)", str(value or "")) or re.fullmatch(r"#?(\d+)", str(value or "").strip())
    return m.group(1) if m else None


def merge_targets(event: Event, project_dir: Path) -> bool:
    """Does this `gh pr merge` name the project's own PR (links.pr)? A bare merge cannot be told."""
    ref, linked = _pr_number(event.pr_ref), _pr_number(_links(project_dir).get("pr"))
    return ref is not None and ref == linked


def _belongs_to_other_project(toplevel: str | None, project_dir: Path) -> bool:
    """The repo is on an sc- branch whose ticket resolves to a different active project."""
    ticket = resolve.branch_ticket(git(toplevel, "rev-parse", "--abbrev-ref", "HEAD")) if toplevel else None
    owners = resolve.projects_for_ticket(ticket) if ticket else []
    return bool(owners) and project_dir not in {Path(os.path.realpath(p)) for p in owners}


def event_matches(event: Event, claim: dict, project_dir: Path) -> bool:
    """Is the event's repository (or a worktree of it) this session's repository or the
    project's linked one?"""
    project_dir = Path(os.path.realpath(project_dir))
    toplevel = git(event.repo_dir, "rev-parse", "--show-toplevel") if event.repo_dir else None
    if not event.repo_slug and _belongs_to_other_project(toplevel, project_dir):
        return False

    # An explicit -R names the repo, whatever the cwd is, so only the slug counts then.
    if event.repo_dir and not event.repo_slug and _under(event.repo_dir, project_dir):
        return True

    if event.repo_slug:
        event_slugs = {s for s in (_slug(event.repo_slug),) if s}
        toplevel = None
    else:
        event_slugs = {s for s in (_origin_slug(toplevel),) if s}

    claim_root = claim.get("repo_root")
    if claim_root:
        if toplevel and os.path.realpath(toplevel) == os.path.realpath(claim_root):
            return True
        if _origin_slug(claim_root) in event_slugs:
            return True

    links = _links(project_dir)
    # The claim's repo goes in as one more project's source, so that its worktrees count too.
    if toplevel and resolve.linking(toplevel, {"claim": {"source": claim_root}, project_dir: links}):
        return True
    linked = links.get("repository")
    if isinstance(linked, str) and linked:
        if linked.startswith(("/", "~")):
            return bool(toplevel) and os.path.realpath(toplevel) == os.path.realpath(os.path.expanduser(linked))
        return _slug(linked) in event_slugs
    return False
