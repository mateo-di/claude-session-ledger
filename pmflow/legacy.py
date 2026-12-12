"""The pm-scaffold subcommands (audit, scaffold, migrate, trim, full, session-start,
session-end, update-links, update-health), kept behavior-compatible with the old script
except where the plugin deliberately changed it; session open/close lives in lifecycle."""

import argparse
import json
import os
import re
import shlex
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from pmflow import commands, lifecycle, sessions, state
from pmflow.gitutil import checkout_root, git, public_url
from pmflow.lifecycle import now_iso
from pmflow.paths import SKIP_DIRS, projects_roots

# ─── Constants ────────────────────────────────────────────────────────────────

REQUIRED_FILES = [".pm-state.json", "README.md", "workplan.md", "implementation-log.md", "testing-plan.md"]
TEMPLATES_DIR = Path.home() / ".claude" / "templates"
# Fallback for any template missing from TEMPLATES_DIR.
BUNDLED_TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"

V3_KNOWN_KEYS = {
    "version", "project_id", "bm_project", "created",
    "current_session", "sessions_history",
    "stats", "health", "links", "custom",
}

TEMPLATE_MAP = {
    ".pm-state.json": "pm-state-template.json",
    "README.md": "readme-template.md",
    "workplan.md": "workplan-template.md",
    "implementation-log.md": "implementation-log-template.md",
    "testing-plan.md": "testing-plan-template.md",
}

# Patterns that indicate unfilled template placeholders
# Match {{word}} but NOT ${{ }} (GitHub Actions) or {{ with dots (Jinja/code)
PLACEHOLDER_RE = re.compile(r"(?<!\$)\{\{[\w\s]+\}\}")
PENDING_ONLY_RE = re.compile(r"^\s*\|.*Pending.*\|\s*$")


# ─── Data Classes ─────────────────────────────────────────────────────────────

@dataclass
class ProjectAudit:
    name: str
    path: Path
    existing_files: list[str] = field(default_factory=list)
    missing_files: list[str] = field(default_factory=list)
    pm_version: str | None = None
    has_bm_project: bool = False
    is_empty: bool = False
    is_migrated: bool = False
    file_count: int = 0


# ─── Helpers ──────────────────────────────────────────────────────────────────

def today_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def infer_bm_project(project_path: Path) -> str:
    """`personal` under the first project root, `work` under any later one."""
    path = project_path.absolute()
    return "work" if any(path.is_relative_to(root.absolute()) for root in projects_roots()[1:]) else "personal"


def scan_dirs(args) -> list[Path]:
    """--dirs, else the first project root; later roots that exist are always added."""
    roots = projects_roots()
    dirs = [Path(d) for d in args.dirs] if args.dirs else roots[:1]
    return dirs + [r for r in roots[1:] if r.is_dir() and r not in dirs]


def read_json(path: Path) -> dict:
    with open(path) as f:
        return json.load(f)


write_json = state.write_json


def discover_projects(dirs: list[Path]) -> list[Path]:
    """Find all project directories, skipping non-project folders."""
    projects = []
    for d in dirs:
        if not d.is_dir():
            continue
        for child in sorted(d.iterdir()):
            if not child.is_dir():
                continue
            if child.name in SKIP_DIRS or child.name.startswith("."):
                continue
            projects.append(child)
    return projects


def render_template(template_name: str, placeholders: dict) -> str:
    """Read a template file and fill placeholders."""
    template_path = TEMPLATES_DIR / template_name
    if not template_path.exists():
        template_path = BUNDLED_TEMPLATES_DIR / template_name
    if not template_path.exists():
        raise FileNotFoundError(f"Template not found: {template_path}")
    content = template_path.read_text()
    for key, value in placeholders.items():
        content = content.replace(f"{{{{{key}}}}}", value)
    return content


# ─── Audit ────────────────────────────────────────────────────────────────────

def audit_project(project_path: Path) -> ProjectAudit:
    audit = ProjectAudit(name=project_path.name, path=project_path)

    # Count all files (not dirs)
    all_items = list(project_path.iterdir())
    audit.file_count = sum(1 for item in all_items if item.is_file())
    audit.is_empty = audit.file_count == 0

    # Check for MIGRATED_TO.md
    audit.is_migrated = (project_path / "MIGRATED_TO.md").exists()

    # Check required files
    for fname in REQUIRED_FILES:
        if (project_path / fname).exists():
            audit.existing_files.append(fname)
        else:
            audit.missing_files.append(fname)

    # Read .pm-state.json metadata
    pm_path = project_path / ".pm-state.json"
    if pm_path.exists():
        try:
            data = read_json(pm_path)
            audit.pm_version = data.get("version")
            audit.has_bm_project = "bm_project" in data
        except (json.JSONDecodeError, OSError):
            audit.pm_version = "INVALID"

    return audit


def cmd_audit(args) -> list[ProjectAudit]:
    dirs = scan_dirs(args)

    projects = discover_projects(dirs)
    audits = [audit_project(p) for p in projects]

    if getattr(args, "json_output", False):
        _print_audit_json(audits)
    else:
        _print_audit_table(audits)

    return audits


def _print_audit_table(audits: list[ProjectAudit]) -> None:
    # Summary stats — exclude migrated from active counts
    total = len(audits)
    migrated = sum(1 for a in audits if a.is_migrated)
    active = [a for a in audits if not a.is_migrated]
    active_count = len(active)
    complete = sum(1 for a in active if not a.missing_files)
    empty = sum(1 for a in active if a.is_empty)
    has_pm = sum(1 for a in active if ".pm-state.json" in a.existing_files)
    has_bm = sum(1 for a in active if a.has_bm_project)

    # Version distribution (active only)
    versions: dict[str, int] = {}
    for a in active:
        v = a.pm_version or "none"
        versions[v] = versions.get(v, 0) + 1

    pct = complete * 100 // active_count if active_count else 0
    print(f"\n{'=' * 70}")
    print(f"  Project Audit Report")
    print(f"{'=' * 70}")
    print(f"  Total projects:      {total} ({active_count} active, {migrated} migrated)")
    print(f"  Complete (5/5):      {complete}/{active_count} ({pct}%)")
    print(f"  Has .pm-state.json:  {has_pm}")
    print(f"  Has bm_project:      {has_bm}")
    print(f"  Empty:               {empty}")
    print(f"  Schema versions:     {versions}")
    print(f"{'=' * 70}\n")

    # Per-project detail
    header = f"  {'Project':<50} {'Files':>5}  {'Version':>8}  {'Flags'}"
    print(header)
    print(f"  {'-' * 78}")

    for a in sorted(audits, key=lambda x: x.name):
        files = f"{len(a.existing_files)}/5"
        version = a.pm_version or "none"
        flags = []
        if a.is_empty:
            flags.append("[EMPTY]")
        if a.is_migrated:
            flags.append("[MIGRATED]")
        if a.missing_files:
            flags.append(f"missing: {', '.join(a.missing_files)}")
        if not a.has_bm_project and ".pm-state.json" in a.existing_files:
            flags.append("[no bm_project]")

        flag_str = " ".join(flags)
        print(f"  {a.name:<50} {files:>5}  {version:>8}  {flag_str}")

    print()


def _print_audit_json(audits: list[ProjectAudit]) -> None:
    data = []
    for a in audits:
        data.append({
            "name": a.name,
            "path": str(a.path),
            "existing_files": a.existing_files,
            "missing_files": a.missing_files,
            "pm_version": a.pm_version,
            "has_bm_project": a.has_bm_project,
            "is_empty": a.is_empty,
            "is_migrated": a.is_migrated,
            "file_count": a.file_count,
        })
    print(json.dumps(data, indent=2))


# ─── Scaffold ─────────────────────────────────────────────────────────────────

def _repo_link(path: str) -> dict | None:
    """The links naming the repo of the work tree at `path`; None outside a work tree."""
    root = checkout_root(path)
    if root is None:
        return None
    link = {"source": root}
    remotes = (git(path, "remote") or "").splitlines()
    name = "origin" if "origin" in remotes else remotes[0] if len(remotes) == 1 else None
    url = public_url(git(path, "remote", "get-url", name) or "") if name else None
    if url:
        link["repository"] = url
    return link


def _detected_link(cwd: str, dirs: list[Path]) -> dict | None:
    """The repo link of `cwd`, unless that repo overlaps a project root or holds the home
    directory: such a repo (a versioned home or projects folder) is not any one project's source."""
    link = _repo_link(cwd)
    top = git(cwd, "rev-parse", "--show-toplevel") if link else None
    if top is None:
        return None
    roots = [Path(os.path.realpath(r)) for r in (*projects_roots(), *dirs)]
    home = Path(os.path.realpath(Path.home()))
    for tree in (top, link["source"]):
        real = Path(os.path.realpath(tree))
        if home.is_relative_to(real) or any(real.is_relative_to(r) or r.is_relative_to(real) for r in roots):
            return None
    return link


def _refuse_enclosing(path: str, source: str, roots) -> None:
    """Exit when `path` only lies inside a repo that holds the home directory or a project root:
    linking such a repo has to be asked for by its top folder."""
    top = git(path, "rev-parse", "--show-toplevel")
    if top and os.path.realpath(top) == os.path.realpath(path):
        return
    held = [Path(os.path.realpath(p)) for p in (Path.home(), *roots)]
    for tree in filter(None, (top, source)):
        if any(p.is_relative_to(os.path.realpath(tree)) for p in held):
            print(f"ERROR: --source {path} is only a folder inside a repository that holds your home "
                  f"directory or a project root; to link it, pass --source {shlex.quote(tree)}",
                  file=sys.stderr)
            sys.exit(1)


def cmd_scaffold(args) -> None:
    dirs = scan_dirs(args)

    projects = discover_projects(dirs)
    only = getattr(args, "only", None)
    if only:
        projects = [p for p in projects if p.name in only]
    dry_run = args.dry_run
    total_created = 0

    # A repo link belongs to one project, so only a run naming exactly one can record it.
    targets = [p for p in projects if not (p / "MIGRATED_TO.md").exists()] if only else []
    source = getattr(args, "source", None)
    link = None
    if source is not None:
        if len(targets) != 1:
            print("ERROR: --source needs --only matching exactly one project folder", file=sys.stderr)
            sys.exit(1)
        path = os.path.expanduser(source)
        link = _repo_link(path)
        if link is None:
            print(f"ERROR: --source is not inside a git work tree: {source}", file=sys.stderr)
            sys.exit(1)
        _refuse_enclosing(path, link["source"], (*projects_roots(), *dirs))
        if (targets[0] / ".pm-state.json").exists():
            # What was typed, not what gets recorded: a bare repo's git directory is no valid --source.
            typed = str(Path(path).absolute())
            print(f"  Not linked: {targets[0].name} already has a .pm-state.json; use: "
                  f"pm update-links {shlex.quote(str(targets[0]))} --source {shlex.quote(typed)}")
    elif len(targets) == 1:
        try:
            cwd = os.getcwd()
        except FileNotFoundError:  # deleted under us: nothing to detect
            cwd = None
        link = _detected_link(cwd, dirs) if cwd else None

    for project_path in projects:
        audit = audit_project(project_path)

        if audit.is_migrated:
            continue

        if not audit.missing_files:
            continue

        # Get created date from .pm-state.json if it exists
        created_date = today_str()
        pm_path = project_path / ".pm-state.json"
        if pm_path.exists():
            try:
                data = read_json(pm_path)
                raw = data.get("created", "")
                if raw:
                    created_date = raw[:10]  # Extract date portion
            except (json.JSONDecodeError, OSError):
                pass

        placeholders = {
            "PROJECT_NAME": project_path.name,
            "DATE": today_str(),
            "CREATED_DATE": created_date,
            "BM_PROJECT": infer_bm_project(project_path),
        }

        for fname in audit.missing_files:
            target = project_path / fname
            template_name = TEMPLATE_MAP.get(fname)
            if not template_name:
                continue

            try:
                content = render_template(template_name, placeholders)
            except FileNotFoundError as e:
                print(f"  WARN: {e}")
                continue

            if dry_run:
                print(f"  [DRY-RUN] Would create: {target}")
            else:
                target.write_text(content)
                print(f"  Created: {target}")
            total_created += 1

            if fname == ".pm-state.json" and link:
                if not dry_run:
                    try:
                        with state.update(project_path) as data:
                            data["links"] = {**(data.get("links") or {}), **link}
                    except (ValueError, AttributeError, TypeError):  # a user's template override
                        print(f"  Not linked: {target}, made from {template_name}, is not a JSON object "
                              f"with an object \"links\"")
                        continue
                label = "[DRY-RUN] Would link" if dry_run else "Linked"
                print(f"  {label}: " + ", ".join(f"{k} {v}" for k, v in link.items()))

    action = "Would create" if dry_run else "Created"
    print(f"\n  {action} {total_created} files across {len(projects)} projects.\n")


# ─── Migrate ──────────────────────────────────────────────────────────────────

def _migrate_data(old: dict, project_path: Path, dry_run: bool) -> tuple[dict | None, dict]:
    """Compute the v3.0 form of `old`. Returns (new, report); new is None when skipped."""
    if not isinstance(old, dict) or any(
        not isinstance(old.get(key, {}), dict) for key in ("stats", "health", "links", "related", "custom")
    ):
        return None, {"project": project_path.name, "status": "error", "reason": "invalid state object"}
    old_version = old.get("version")
    if old_version == "3.0":
        return None, {"project": project_path.name, "status": "skipped", "reason": "already v3.0"}
    if old_version not in (None, "1.0", "2.0"):
        return None, {"project": project_path.name, "status": "error", "reason": "unsupported state version"}

    custom = old.get("custom", {}).copy()

    def same_json(left, right):
        # Python equality conflates booleans and numbers, even inside containers.
        return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)

    def preserve(key, value):
        while key in custom and not same_json(custom[key], value):
            key = "legacy_" + key
        custom.setdefault(key, value)

    # Build v3.0 structure
    new: dict = {
        "version": "3.0",
        "project_id": old.get("project_id", project_path.name),
        "bm_project": old.get("bm_project", infer_bm_project(project_path)),
        "created": old.get("created", now_iso()),
    }

    # ── current_session ──
    # v2.0 uses "session", v1.0 uses "current_session"
    if "current_session" in old:
        new["current_session"] = old["current_session"]
        if "session" in old:
            preserve("session", old["session"])
    elif "session" in old:
        session = old["session"]
        if isinstance(session, dict) and session.get("active") and session.get("started"):
            new["current_session"] = {
                "started": session["started"],
                "focus": session.get("focus"),
                "completed_todos": 0,
                "commits": 0,
                "decisions": [],
                **{key: value for key, value in session.items() if key != "active"},
            }
        else:
            new["current_session"] = None
            if session is not None:
                preserve("session", session)
    else:
        new["current_session"] = None

    # ── sessions_history ──
    new["sessions_history"] = old.get("sessions_history", [])

    # ── stats ──
    old_stats = old.get("stats", {})
    old_health = old.get("health", {})
    new["stats"] = {
        "total_sessions": old_stats.get("total_sessions", 0),
        "total_time_minutes": old_stats.get("total_time_minutes", 0),
        "total_commits": old_stats.get("total_commits", 0),
        "last_activity": (
            old_stats.get("last_activity")
            or old_health.get("last_activity")
            or old.get("created", now_iso())
        ),
        "completion_percentage": old_stats.get("completion_percentage", 0),
        "goals_completed": old_stats.get("goals_completed", 0),
        "goals_total": old_stats.get("goals_total", 0),
    }
    new["stats"].update({key: value for key, value in old_stats.items() if key not in new["stats"]})

    # ── health ──
    new["health"] = {"status": "active", "blockers": [], **old_health}
    if same_json(old_health.get("last_activity"), new["stats"]["last_activity"]):
        new["health"].pop("last_activity", None)

    # ── links ──
    old_links = old.get("links", {})
    old_related = old.get("related", {})
    pr = old_links.get("pr") or old.get("pr")

    new["links"] = {
        "repository": old_links.get("repository") or old_related.get("repo"),
        "branch": old_links.get("branch") or old_related.get("branch"),
        "ticket": old_links.get("ticket") or old_related.get("ticket"),
        "pr": pr if isinstance(pr, (str, int)) else None,
        **{key: value for key, value in old_links.items() if key not in ("repository", "branch", "ticket", "pr")},
    }

    # ── custom (everything unrecognized) ──
    for key, value in old.items():
        if key not in V3_KNOWN_KEYS and key not in ("session", "related", "metadata"):
            preserve(key, value)

    if old_links.get("pr") is not None and not same_json(old_links["pr"], new["links"]["pr"]):
        preserve("pr", old_links["pr"])

    if "path" in old_related:
        preserve("related_path", old_related["path"])
    mapped = {"repo": "repository", "branch": "branch", "ticket": "ticket"}
    if any(key != "path" and (key not in mapped or not same_json(value, new["links"][mapped[key]]))
           for key, value in old_related.items()):
        preserve("related", old_related)

    # Preserve metadata if it existed (some old files have this)
    if "metadata" in old:
        preserve("metadata", old["metadata"])

    new["custom"] = custom

    changes = []
    if old_version != "3.0":
        changes.append(f"version: {old_version} → 3.0")
    if "bm_project" not in old:
        changes.append(f"added bm_project: {new['bm_project']}")
    if "session" in old and "current_session" not in old:
        changes.append("session → current_session")
    if "related" in old:
        changes.append("related → links")
    if custom and not same_json(custom, old.get("custom", {})):
        custom_keys = [k for k in custom if k not in old.get("custom", {})]
        if custom_keys:
            changes.append(f"moved to custom: {', '.join(custom_keys)}")

    report = {
        "project": project_path.name,
        "status": "migrated" if not dry_run else "would_migrate",
        "old_version": old_version,
        "changes": changes,
    }

    return new, report


def migrate_pm_state(project_path: Path, dry_run: bool) -> dict | None:
    """Migrate a .pm-state.json to v3.0. Returns migration report or None if skipped."""
    pm_path = project_path / ".pm-state.json"
    if not pm_path.exists():
        return None

    try:
        if dry_run:
            _, report = _migrate_data(read_json(pm_path), project_path, dry_run)
            return report

        # Read and compute under the lock so a concurrent writer's change is kept.
        with state.update(project_path) as current:
            new, report = _migrate_data(current, project_path, dry_run)
            if new is None:
                raise state.Skip
            current.clear()
            current.update(new)
        return report
    except (json.JSONDecodeError, OSError) as e:
        return {"project": project_path.name, "status": "error", "reason": str(e)}


def cmd_migrate(args) -> None:
    dirs = scan_dirs(args)

    projects = discover_projects(dirs)
    dry_run = args.dry_run
    reports = []

    for project_path in projects:
        report = migrate_pm_state(project_path, dry_run)
        if report:
            reports.append(report)

    # Print results
    migrated = [r for r in reports if r["status"] in ("migrated", "would_migrate")]
    skipped = [r for r in reports if r["status"] == "skipped"]
    errors = [r for r in reports if r["status"] == "error"]

    prefix = "[DRY-RUN] " if dry_run else ""
    print(f"\n{'=' * 70}")
    print(f"  {prefix}Migration Report")
    print(f"{'=' * 70}")
    print(f"  Migrated:  {len(migrated)}")
    print(f"  Skipped:   {len(skipped)}")
    print(f"  Errors:    {len(errors)}")
    print(f"{'=' * 70}\n")

    for r in migrated:
        print(f"  {r['project']}: {r['old_version']} → 3.0")
        for change in r.get("changes", []):
            print(f"    - {change}")

    for r in errors:
        print(f"  ERROR {r['project']}: {r['reason']}")

    print()


# ─── Trim ─────────────────────────────────────────────────────────────────────

def _parse_sections(content: str) -> list[dict]:
    """Parse markdown into sections: [{heading, level, start_line, end_line, lines}]."""
    lines = content.split("\n")
    sections: list[dict] = []
    current: dict | None = None

    for i, line in enumerate(lines):
        heading_match = re.match(r"^(#{1,6})\s+(.+)", line)
        if heading_match:
            if current is not None:
                current["end_line"] = i
            current = {
                "heading": heading_match.group(2).strip(),
                "level": len(heading_match.group(1)),
                "start_line": i,
                "end_line": len(lines),
                "lines": [],
            }
            sections.append(current)
        elif current is not None:
            current["lines"].append(line)

    if current is not None:
        current["end_line"] = len(lines)

    return sections


def _section_is_placeholder_only(section: dict) -> bool:
    """Check if a section contains only placeholder content (no real user content)."""
    # Filter out lines inside code fences
    content_lines = []
    in_code_fence = False
    for line in section["lines"]:
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code_fence = not in_code_fence
            continue
        if in_code_fence:
            continue  # Skip code block content entirely
        if stripped and not stripped.startswith("---") and not stripped.startswith("|--"):
            content_lines.append(line)

    # If the section had code blocks, it has real content
    if any(line.strip().startswith("```") for line in section["lines"]):
        return False

    if not content_lines:
        return True  # Truly empty section

    real_lines = 0
    for line in content_lines:
        stripped = line.strip()
        # Skip HTML comments
        if stripped.startswith("<!--") or stripped.startswith("-->"):
            continue
        # Skip table headers
        if stripped.startswith("| ") and any(h in stripped for h in ("Date", "Risk", "Issue", "Decision", "Phase", "Status")):
            if PLACEHOLDER_RE.search(stripped):
                continue
        # Check for placeholder patterns
        has_placeholder = bool(PLACEHOLDER_RE.search(stripped))
        is_pending_only = bool(PENDING_ONLY_RE.match(stripped))
        is_template_marker = stripped in ("|", "| |", "---")

        if not has_placeholder and not is_pending_only and not is_template_marker:
            real_lines += 1

    return real_lines == 0


def _find_html_comment_ranges(content: str) -> list[tuple[int, int]]:
    """Find line ranges that are inside HTML comments (<!-- ... -->)."""
    lines = content.split("\n")
    ranges = []
    in_comment = False
    start = 0
    for i, line in enumerate(lines):
        if "<!--" in line and "-->" not in line:
            in_comment = True
            start = i
        elif "-->" in line and in_comment:
            ranges.append((start, i))
            in_comment = False
        elif "<!--" in line and "-->" in line:
            ranges.append((i, i))  # Single-line comment
    return ranges


def trim_file(file_path: Path, dry_run: bool) -> dict | None:
    """Trim unfilled placeholder sections from a markdown file. Returns report or None."""
    if not file_path.exists():
        return None

    content = file_path.read_text()

    # Skip files without any placeholders (outside of code fences and HTML comments)
    # Quick check — refined below
    if not PLACEHOLDER_RE.search(content):
        return None

    sections = _parse_sections(content)
    lines = content.split("\n")
    comment_ranges = _find_html_comment_ranges(content)
    lines_to_remove: set[int] = set()
    removed_sections: list[str] = []

    def line_in_comment(line_num: int) -> bool:
        return any(start <= line_num <= end for start, end in comment_ranges)

    for section in sections:
        # Never remove sections inside HTML comments (e.g., session template)
        if line_in_comment(section["start_line"]):
            continue
        if _section_is_placeholder_only(section):
            # Mark all lines in this section for removal (heading + content)
            for line_num in range(section["start_line"], section["end_line"]):
                if not line_in_comment(line_num):
                    lines_to_remove.add(line_num)
            removed_sections.append(section["heading"])

    if not lines_to_remove:
        return None

    # Also remove separator lines (---) immediately before removed sections
    # and trailing separators
    new_lines = []
    for i, line in enumerate(lines):
        if i in lines_to_remove:
            continue
        new_lines.append(line)

    # Clean up consecutive separator lines and trailing separators
    cleaned: list[str] = []
    for line in new_lines:
        if line.strip() == "---" and cleaned and cleaned[-1].strip() == "---":
            continue  # Skip consecutive separators
        cleaned.append(line)

    # Remove trailing separator + empty lines
    while cleaned and cleaned[-1].strip() in ("---", ""):
        cleaned.pop()
    cleaned.append("")  # Ensure trailing newline

    new_content = "\n".join(cleaned)

    report = {
        "file": str(file_path),
        "removed_sections": removed_sections,
        "lines_removed": len(lines_to_remove),
    }

    if not dry_run:
        file_path.write_text(new_content)

    return report


def cmd_trim(args) -> None:
    dirs = scan_dirs(args)

    projects = discover_projects(dirs)
    dry_run = args.dry_run
    trim_files = ["README.md", "workplan.md", "implementation-log.md", "testing-plan.md"]
    reports = []

    for project_path in projects:
        for fname in trim_files:
            report = trim_file(project_path / fname, dry_run)
            if report:
                reports.append(report)

    prefix = "[DRY-RUN] " if dry_run else ""
    print(f"\n{'=' * 70}")
    print(f"  {prefix}Trim Report")
    print(f"{'=' * 70}")
    print(f"  Files trimmed: {len(reports)}")
    print(f"{'=' * 70}\n")

    for r in reports:
        rel_path = r["file"].replace(str(Path.home()), "~")
        print(f"  {rel_path}")
        print(f"    Removed sections: {', '.join(r['removed_sections'])}")
        print(f"    Lines removed: {r['lines_removed']}")

    print()


# ─── Session Lifecycle ────────────────────────────────────────────────────────

def cmd_session_start(args) -> None:
    project_path = Path(args.project_path).resolve()
    pm_path = project_path / ".pm-state.json"

    if not pm_path.exists():
        print(f"ERROR: No .pm-state.json found at {pm_path}", file=sys.stderr)
        sys.exit(1)

    sid = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if sid:
        return commands.session_start_bound(args, project_path, sid)

    timestamp = now_iso()
    focus = args.focus

    with state.update(project_path) as data:
        if data.get("version") != "3.0":
            print(f"WARN: .pm-state.json is not v3.0 (version: {data.get('version')}). Run 'migrate' first.", file=sys.stderr)

        # Auto-close existing session if one is active
        if data.get("current_session") is not None:
            lifecycle.auto_close(data)

        stats = lifecycle.open_session(data, focus, timestamp)

    # Output env vars for hooks
    print(f"PM_PROJECT_NAME={project_path.name}")
    print(f"PM_PROJECT_DIR={project_path}")
    print(f"PM_SESSION_ACTIVE=true")
    print(f"PM_TOTAL_SESSIONS={stats['total_sessions']}")
    print(f"PM_LAST_ACTIVITY={timestamp}")
    print(f"PM_STATUS={data.get('health', {}).get('status', 'active')}")
    if focus:
        print(f"PM_SESSION_FOCUS={focus}")


ABANDONED_SUMMARY = "[abandoned] closed without session-end"


def cmd_session_end(args) -> None:
    project_path = Path(args.project_path).resolve()
    pm_path = project_path / ".pm-state.json"

    if not pm_path.exists():
        print(f"ERROR: No .pm-state.json found at {pm_path}", file=sys.stderr)
        sys.exit(1)

    sid = os.environ.get("CLAUDE_CODE_SESSION_ID")
    if sid and not args.abandoned:
        if commands.session_end_bound(args, project_path, sid):
            return

    if args.abandoned:
        live = len(sessions.live_others(project_path))
        if live:
            print(f"Skipped: {live} live Claude session(s) attached")
            return
        closed = False
        with state.update(project_path) as data:
            if data.get("current_session") is None:
                print("WARN: No active session to end.", file=sys.stderr)
                raise state.Skip
            started = data["current_session"].get("started")
            lifecycle.close_session(data, ABANDONED_SUMMARY, abandoned=True)
            closed = True
        if closed:
            print(f"Session closed as abandoned (started {started})")
        return

    duration = None
    with state.update(project_path) as data:
        current = data.get("current_session")

        if current is None:
            print("WARN: No active session to end.", file=sys.stderr)
            raise state.Skip

        duration, commits, todos = lifecycle.close_session(
            data, args.summary or "Session ended", args.commits, args.todos
        )

    if duration is None:
        return

    print(f"Session ended: {duration} min | {commits} commits | {todos} todos completed")


def _classify_session(data: dict, now: datetime, days: int) -> tuple[str, str, str | None]:
    """Return (kind, detail, started): kind is none, skip, recent or old."""
    current = data.get("current_session")
    if current is None:
        return "none", "", None
    started = current.get("started")
    if not started:
        return "skip", "missing started", None
    try:
        start_dt = datetime.fromisoformat(str(started).replace("Z", "+00:00"))
        if start_dt.tzinfo is None:
            start_dt = start_dt.replace(tzinfo=timezone.utc)
        age = now - start_dt
    except (ValueError, TypeError):
        return "skip", f"unparseable started: {started}", started
    if age <= timedelta(days=days):
        return "recent", "", started
    return "old", f"{age.days}d", started


def cmd_close_abandoned(args) -> None:
    dirs = scan_dirs(args)

    now = datetime.now(timezone.utc)
    closed = 0
    skipped = 0

    for project_path in discover_projects(dirs):
        if (project_path / "MIGRATED_TO.md").exists():
            continue
        pm_path = project_path / ".pm-state.json"
        if not pm_path.exists():
            continue

        try:
            if args.dry_run:
                kind, detail, started = _classify_session(read_json(pm_path), now, args.older_than)
                live = len(sessions.live_others(project_path)) if kind == "old" else 0
                if live:
                    kind, detail = "skip", f"{live} live Claude session(s) attached"
            else:
                with state.update(project_path) as data:
                    kind, detail, started = _classify_session(data, now, args.older_than)
                    if kind == "old":
                        live = len(sessions.live_others(project_path))
                        if live:
                            kind, detail = "skip", f"{live} live Claude session(s) attached"
                    if kind != "old":
                        raise state.Skip
                    lifecycle.close_session(data, ABANDONED_SUMMARY, abandoned=True)
        except Exception as e:  # one bad project must not abort the run; update() writes only on success
            kind, detail, started = "skip", f"{type(e).__name__}: {e}", None

        if kind == "old":
            print(f"  {project_path}  started={started}  age={detail}")
            closed += 1
        elif kind == "skip":
            print(f"  {project_path}  skipped: {detail}")
            skipped += 1

    action = "Would close" if args.dry_run else "Closed"
    print(f"\n  {action} {closed} sessions. Skipped {skipped}.\n")


# ─── Update Links ─────────────────────────────────────────────────────────────

def cmd_update_links(args) -> None:
    """Update one or more fields in the links section of .pm-state.json."""
    project_path = Path(args.project_path).resolve()
    pm_path = project_path / ".pm-state.json"

    if not pm_path.exists():
        print(f"ERROR: No .pm-state.json found at {pm_path}", file=sys.stderr)
        sys.exit(1)

    if args.source:
        path = os.path.expanduser(args.source)
        root = checkout_root(path)
        if root is None:
            print(f"ERROR: --source is not inside a git work tree: {args.source}", file=sys.stderr)
            sys.exit(1)
        _refuse_enclosing(path, root, projects_roots())
        args.source = root

    updated = []
    with state.update(project_path) as data:
        links = data.setdefault("links", {})

        for field in ("repository", "branch", "ticket", "pr", "source"):
            value = getattr(args, field, None)
            if value is not None:
                if value == "":
                    links[field] = None
                    updated.append(f"{field}: cleared")
                else:
                    links[field] = value
                    updated.append(f"{field}: {value}")

        if args.repo_default is not None:
            links["repo_default"] = args.repo_default
            updated.append(f"repo_default: {json.dumps(args.repo_default)}")

        if not updated:
            print("No link fields specified to update.")
            raise state.Skip

        data.setdefault("stats", {})["last_activity"] = now_iso()
    for u in updated:
        print(f"  Updated links.{u}")


# ─── Update Health ────────────────────────────────────────────────────────────

VALID_STATUSES = {"active", "stale", "blocked", "completed", "archived"}


def cmd_update_health(args) -> None:
    """Update health status, completion percentage, or blockers."""
    project_path = Path(args.project_path).resolve()
    pm_path = project_path / ".pm-state.json"

    if not pm_path.exists():
        print(f"ERROR: No .pm-state.json found at {pm_path}", file=sys.stderr)
        sys.exit(1)

    updated = []
    with state.update(project_path) as data:
        health = data.setdefault("health", {})
        stats = data.setdefault("stats", {})

        if args.status:
            if args.status not in VALID_STATUSES:
                print(f"ERROR: Invalid status '{args.status}'. Valid: {VALID_STATUSES}", file=sys.stderr)
                sys.exit(1)
            health["status"] = args.status
            updated.append(f"status: {args.status}")

        if args.completion is not None:
            stats["completion_percentage"] = max(0, min(100, args.completion))
            updated.append(f"completion: {args.completion}%")

        if args.blocker:
            blockers = health.setdefault("blockers", [])
            blockers.append(args.blocker)
            updated.append(f"blocker added: {args.blocker}")

        if args.clear_blockers:
            health["blockers"] = []
            updated.append("blockers: cleared")

        if not updated:
            print("No health fields specified to update.")
            raise state.Skip

        stats["last_activity"] = now_iso()
    for u in updated:
        print(f"  Updated {u}")


# ─── Full ─────────────────────────────────────────────────────────────────────

def cmd_full(args) -> None:
    print("=== Phase 1: Audit ===")
    cmd_audit(args)
    print("=== Phase 2: Scaffold ===")
    cmd_scaffold(args)
    print("=== Phase 3: Migrate ===")
    cmd_migrate(args)
    print("=== Phase 4: Trim ===")
    cmd_trim(args)


# ─── CLI ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Standardize project folder structure and manage session lifecycle.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # Shared arguments for bulk commands
    def add_bulk_args(p):
        p.add_argument("--dirs", nargs="+", help="Project directories to scan (default: ~/projects/)")

    def add_dry_run(p):
        p.add_argument("--dry-run", action="store_true", help="Show what would change without writing")

    # audit
    p_audit = subparsers.add_parser("audit", help="Scan projects and report structure compliance")
    add_bulk_args(p_audit)
    p_audit.add_argument("--json", dest="json_output", action="store_true", help="Output as JSON")
    p_audit.set_defaults(func=cmd_audit)

    # scaffold
    p_scaffold = subparsers.add_parser("scaffold", help="Create missing standard files from templates")
    add_bulk_args(p_scaffold)
    add_dry_run(p_scaffold)
    p_scaffold.add_argument("--only", nargs="+", help="Limit to these project names")
    p_scaffold.add_argument("--source", metavar="PATH",
                            help="Link the new project (one --only name) to the git repo at PATH")
    p_scaffold.set_defaults(func=cmd_scaffold)

    # migrate
    p_migrate = subparsers.add_parser("migrate", help="Upgrade .pm-state.json to v3.0 schema")
    add_bulk_args(p_migrate)
    add_dry_run(p_migrate)
    p_migrate.set_defaults(func=cmd_migrate)

    # trim
    p_trim = subparsers.add_parser("trim", help="Strip unfilled placeholder content from markdown files")
    add_bulk_args(p_trim)
    add_dry_run(p_trim)
    p_trim.set_defaults(func=cmd_trim)

    # full
    p_full = subparsers.add_parser("full", help="Run audit → scaffold → migrate → trim")
    add_bulk_args(p_full)
    add_dry_run(p_full)
    p_full.add_argument("--json", dest="json_output", action="store_true", default=False)
    p_full.set_defaults(func=cmd_full)

    # session-start
    p_start = subparsers.add_parser("session-start", help="Mark a session as active")
    p_start.add_argument("project_path", help="Absolute path to project directory")
    p_start.add_argument("--focus", help="Session focus description")
    p_start.set_defaults(func=cmd_session_start)

    # session-end
    p_end = subparsers.add_parser("session-end", help="Close an active session")
    p_end.add_argument("project_path", help="Absolute path to project directory")
    p_end.add_argument("--summary", help="Session summary")
    p_end.add_argument("--commits", type=int, help="Number of commits made")
    p_end.add_argument("--todos", type=int, help="Number of todos completed")
    p_end.add_argument("--abandoned", action="store_true",
                       help="Close as abandoned: no time counted, last_activity untouched")
    p_end.set_defaults(func=cmd_session_end)

    # close-abandoned
    p_aband = subparsers.add_parser("close-abandoned", help="Close sessions older than N days as abandoned")
    add_bulk_args(p_aband)
    add_dry_run(p_aband)
    p_aband.add_argument("--older-than", type=int, required=True, metavar="DAYS",
                         help="Close sessions started more than DAYS days ago")
    p_aband.set_defaults(func=cmd_close_abandoned)

    # update-links
    p_links = subparsers.add_parser("update-links", help="Update links in .pm-state.json")
    p_links.add_argument("project_path", help="Absolute path to project directory")
    p_links.add_argument("--repository",
                         help="Repository URL (a network URL also resolves the repo's clones to the project)")
    p_links.add_argument("--branch", help="Current working branch")
    p_links.add_argument("--ticket", help="Shortcut ticket URL or sc-XXXXX")
    p_links.add_argument("--pr", help="Pull request URL")
    p_links.add_argument("--source", metavar="PATH",
                         help="Local git repo of the project (stored as its main checkout, else its git directory)")
    p_links.add_argument("--repo-default", action=argparse.BooleanOptionalAction, default=None,
                         help="Resolve to this project when several link the same repo")
    p_links.set_defaults(func=cmd_update_links)

    # update-health
    p_health = subparsers.add_parser("update-health", help="Update health status and completion")
    p_health.add_argument("project_path", help="Absolute path to project directory")
    p_health.add_argument("--status", help="Project status (active|stale|blocked|completed|archived)")
    p_health.add_argument("--completion", type=int, help="Completion percentage (0-100)")
    p_health.add_argument("--blocker", help="Add a blocker description")
    p_health.add_argument("--clear-blockers", action="store_true", help="Clear all blockers")
    p_health.set_defaults(func=cmd_update_health)

    from pmflow import commands
    commands.register(subparsers)

    def run_portfolio(args):
        from pmflow.portfolio import dispatch
        dispatch(args)

    p_portfolio = subparsers.add_parser("portfolio", help="Reconcile configured personal boards without remote writes")
    p_portfolio.add_argument("--json", dest="json_output", action="store_true")
    portfolio_mode = p_portfolio.add_mutually_exclusive_group()
    portfolio_mode.add_argument("--dry-run", action="store_true", help="Leave the local portfolio snapshot unchanged")
    portfolio_mode.add_argument("--accept-fields", metavar="TOKEN", help="Acknowledge the saved field changes locally")
    p_portfolio.set_defaults(func=run_portfolio)

    p_update = subparsers.add_parser("portfolio-update", help="Preview or confirm one adopted portfolio field")
    p_update.add_argument("number", type=int, help="Personal GitHub Project number")
    p_update.add_argument("key", help="Existing portfolio key")
    change = p_update.add_mutually_exclusive_group(required=True)
    change.add_argument("--state", help="pending, in_progress, in_review, blocked, paused, or done")
    change.add_argument("--next-step", help="New next step in plain text")
    change.add_argument("--recover", action="store_true", help="Check an uncertain update without sending")
    p_update.add_argument("--apply", metavar="TOKEN", help="Send only the previously reviewed change")
    p_update.add_argument("--json", dest="json_output", action="store_true")
    p_update.set_defaults(func=run_portfolio)

    p_link = subparsers.add_parser("portfolio-link-issue", help="Adopt an existing blank issue card one field at a time")
    p_link.add_argument("number", type=int, help="Personal GitHub Project number")
    p_link.add_argument("key", help="New portfolio key")
    p_link.add_argument("--item-id", required=True)
    p_link.add_argument("--issue-url", required=True)
    p_link.add_argument("--state", required=True, choices=("pending", "in_progress"))
    p_link.add_argument("--next-step", required=True)
    link_mode = p_link.add_mutually_exclusive_group()
    link_mode.add_argument("--apply", metavar="TOKEN", help="Send only the previously reviewed field")
    link_mode.add_argument("--recover", action="store_true", help="Check an uncertain field without sending")
    p_link.add_argument("--json", dest="json_output", action="store_true")
    p_link.set_defaults(func=run_portfolio)

    args = parser.parse_args()
    if args.command == "session-end" and args.abandoned and (
        args.summary is not None or args.commits is not None or args.todos is not None
    ):
        parser.error("--abandoned cannot be combined with --summary, --commits or --todos")
    args.func(args)


if __name__ == "__main__":
    main()
