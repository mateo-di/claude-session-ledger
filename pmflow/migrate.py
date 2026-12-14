"""Non-destructive, idempotent GitHub Projects -> Linear migration engine (stdlib only)."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from pmflow.linear_provider import (
    CONFIRMED,
    FREE_TIER_ISSUE_LIMIT,
    FREE_TIER_WARNING_THRESHOLD,
    STATE_NAMES,
    LinearConfig,
    LinearTracker,
    redact_secrets,
    render_description,
)
from pmflow.paths import data_dir
from pmflow.task_policy import _config_path, _path_value, _read_config
from pmflow.task_provider import FIELDS, ConfigurationError, ReadError
from pmflow.task_store import STATES, TaskError

EXPORT_VERSION = 1
MANIFEST_VERSION = 1
DEFAULT_EXPORT_FILENAME = "github-export.json"
DEFAULT_MANIFEST_FILENAME = "migration-github-to-linear.json"

JsonObject = dict[str, Any]
GitHubGraphQLRunner = Callable[[str, JsonObject], JsonObject]

_ALL_PM_FIELDS: tuple[str, ...] = (*FIELDS, "publication")
_DATE_FIELDS = frozenset({"started_on", "progressed_on", "followup_on", "pause_review_on", "closed_on"})

_PM_GITHUB_FIELDS: Mapping[str, tuple[str, str]] = {
    "task_key": ("Clave PM", "TEXT"),
    "state": ("Estado PM", "SINGLE_SELECT"),
    "next_step": ("Próximo paso", "TEXT"),
    "blocker": ("Bloqueo", "TEXT"),
    "unblock": ("Desbloqueo", "TEXT"),
    "pause_reason": ("Motivo de pausa", "TEXT"),
    "evidence": ("Evidencia", "TEXT"),
    "started_on": ("Inicio", "DATE"),
    "progressed_on": ("Último avance", "DATE"),
    "followup_on": ("Seguimiento", "DATE"),
    "pause_review_on": ("Revisar pausa", "DATE"),
    "closed_on": ("Cierre", "DATE"),
    "publication": ("Publicación PM", "SINGLE_SELECT"),
}

_GH_ENV = frozenset({
    "HOME",
    "PATH",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS",
    "LANG",
    "LC_ALL",
})
_LOGIN_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}")
_PROJECT_ID_RE = re.compile(r"PVT_[a-zA-Z0-9_-]{1,250}")
_GITHUB_ITEM_URL_RE = re.compile(
    r"^https://github\.com/([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+)/(issues|pull)/([1-9][0-9]*)$"
)
_READONLY_OP_RE = re.compile(r"^\s*(?:#[^\n]*\n\s*)*query\b", re.IGNORECASE)
_MUTATION_OP_RE = re.compile(r"(?:^|\n)\s*mutation\b", re.IGNORECASE)

_STATE_ALIASES: Mapping[str, str] = {
    # Canonical PM states
    "pending": "pending",
    "in_progress": "in_progress",
    "in_review": "in_review",
    "blocked": "blocked",
    "paused": "paused",
    "done": "done",
    # Spanish PM labels (with and without accents)
    "pendiente": "pending",
    "en curso": "in_progress",
    "en progreso": "in_progress",
    "en revisión": "in_review",
    "en revision": "in_review",
    "bloqueada": "blocked",
    "bloqueado": "blocked",
    "pausada": "paused",
    "pausado": "paused",
    "terminada": "done",
    "terminado": "done",
    "completada": "done",
    "completado": "done",
    # English aliases
    "todo": "pending",
    "to do": "pending",
    "in progress": "in_progress",
    "in review": "in_review",
    "review": "in_review",
    "backlog": "paused",
    "completed": "done",
    "complete": "done",
    "closed": "done",
    "canceled": "done",
    "cancelled": "done",
}


def _field_column_gql(key: str, name: str, kind: str) -> str:
    suffix, field_expr = {
        "TEXT": ("Text", "text"),
        "DATE": ("Date", "date"),
        "SINGLE_SELECT": ("SingleSelect", "optionId name"),
    }[kind]
    return (
        f'{key}: fieldValueByName(name: "{name}") '
        f"{{ __typename ... on ProjectV2ItemField{suffix}Value {{ {field_expr} }} }}"
    )


_EXPORT_FIELD_COLUMNS = "\n".join(
    f"              {_field_column_gql(key, name, kind)}"
    for key, (name, kind) in _PM_GITHUB_FIELDS.items()
)

# Strictly read-only GraphQL query: never define or invoke any GitHub mutation in this module.
_EXPORT_BOARD_QUERY = f"""
    query PMMigrateExportBoard($owner: String!, $number: Int!, $after: String) {{
      viewer {{ login }}
      user(login: $owner) {{
        projectV2(number: $number) {{
          id number title url public closed
          owner {{ ... on User {{ login }} }}
          items(first: 50, after: $after, archivedStates: [NOT_ARCHIVED]) {{
            pageInfo {{ hasNextPage endCursor }}
            nodes {{
              id isArchived type
              content {{
                __typename
                ... on DraftIssue {{ id title body }}
                ... on Issue {{ id title body url state }}
                ... on PullRequest {{ id title body url state }}
              }}
{_EXPORT_FIELD_COLUMNS}
            }}
          }}
        }}
      }}
    }}
"""


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _nonempty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_valid_iso_date(value: object) -> bool:
    if not isinstance(value, str) or len(value) != 10:
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _truncate(text: str, limit: int = 72) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 3].rstrip() + "..."


def default_portfolio_config_path() -> Path:
    return _config_path().with_name("portfolio.toml")


def default_portfolio_snapshot_path() -> Path:
    return data_dir() / "portfolio.json"


def default_manifest_path() -> Path:
    return data_dir() / DEFAULT_MANIFEST_FILENAME


def default_export_path() -> Path:
    return data_dir() / DEFAULT_EXPORT_FILENAME


def source_marker(board_number: int, item_id: str) -> str:
    return f"<!-- pm-flow:source:github:{board_number}:{item_id} -->"


def write_private_json(path: Path, payload: Mapping[str, Any]) -> Path:
    """Atomically write JSON with strict owner-only 0600 permissions."""
    target = Path(path).expanduser().absolute()
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    for _ in range(8):
        tmp = target.parent / f".pm-migrate-{os.urandom(16).hex()}.tmp"
        if tmp == target:
            continue
        try:
            fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            continue
        break
    else:
        raise FileExistsError("Could not reserve a temporary file for private JSON write")
    try:
        try:
            with os.fdopen(fd, "w", encoding="utf-8", closefd=False) as handle:
                handle.write(text)
                handle.flush()
                os.fsync(fd)
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    return target


def _assert_readonly_query(query: str) -> None:
    if not isinstance(query, str) or not _READONLY_OP_RE.match(query) or _MUTATION_OP_RE.search(query):
        raise ConfigurationError("Migration export strictly permits read-only GraphQL queries")


def _gh_readonly_graphql(
    login: str,
    pin_cwd: Path,
    query: str,
    variables: JsonObject,
) -> JsonObject:
    """Execute a strictly read-only GraphQL query against GitHub via gh autoaccount."""
    _assert_readonly_query(query)
    env = {key: value for key, value in os.environ.items() if key in _GH_ENV}
    env.update(
        GH_PROMPT_DISABLED="1",
        GH_NO_UPDATE_NOTIFIER="1",
        GH_NO_EXTENSION_UPDATE_NOTIFIER="1",
    )
    try:
        result = subprocess.run(
            [
                "gh",
                "autoaccount",
                "exec",
                "--require-pin",
                "--expect-user",
                login,
                "--verify-identity",
                "--",
                "gh",
                "api",
                "graphql",
                "--hostname",
                "github.com",
                "--input",
                "-",
            ],
            cwd=pin_cwd,
            env=env,
            input=json.dumps({"query": query, "variables": variables}),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        raise ReadError("GitHub read-only export command failed") from None
    if result.returncode != 0:
        raise ReadError("GitHub read-only export command failed")
    try:
        decoded = json.loads(result.stdout)
    except ValueError:
        raise ReadError("GitHub read-only export returned invalid JSON") from None
    if not isinstance(decoded, dict):
        raise ReadError("GitHub read-only export returned an unexpected response")
    return decoded


def _load_portfolio_config(path: Path) -> tuple[str, Path, list[dict[str, Any]]]:
    config_path = Path(path).expanduser()
    try:
        mode = stat.S_IMODE(config_path.lstat().st_mode)
    except OSError:
        raise ConfigurationError(f"Portfolio configuration not found: {config_path}") from None
    if mode != 0o600:
        raise ConfigurationError("Portfolio configuration requires mode 0600")
    try:
        config = _read_config(config_path)
    except (OSError, ValueError):
        raise ConfigurationError("Invalid or unreadable portfolio configuration") from None
    if (
        set(config) != {"version", "login", "pin_cwd", "destinations"}
        or type(config["version"]) is not int
        or config["version"] != 1
        or not isinstance(config["login"], str)
        or not _LOGIN_RE.fullmatch(config["login"])
        or not isinstance(config["pin_cwd"], str)
        or not isinstance(config["destinations"], list)
        or not config["destinations"]
    ):
        raise ConfigurationError("Invalid portfolio configuration")
    try:
        pin_cwd = _path_value(config["pin_cwd"])
    except (OSError, ValueError):
        raise ConfigurationError("Invalid pin_cwd directory in portfolio configuration") from None
    if not pin_cwd.is_dir() or pin_cwd.parent == pin_cwd:
        raise ConfigurationError("Invalid pin_cwd directory in portfolio configuration")

    destinations: list[dict[str, Any]] = []
    seen_numbers: set[int] = set()
    seen_ids: set[str] = set()
    for dest in config["destinations"]:
        if (
            not isinstance(dest, dict)
            or set(dest) != {"number", "project_id"}
            or type(dest["number"]) is not int
            or not 1 <= dest["number"] <= 2**31 - 1
            or not isinstance(dest["project_id"], str)
            or not _PROJECT_ID_RE.fullmatch(dest["project_id"])
            or dest["number"] in seen_numbers
            or dest["project_id"] in seen_ids
        ):
            raise ConfigurationError("Invalid or duplicate portfolio destination")
        seen_numbers.add(dest["number"])
        seen_ids.add(dest["project_id"])
        destinations.append({"number": dest["number"], "project_id": dest["project_id"]})
    return config["login"], pin_cwd, destinations


def _extract_field_value(raw: object, kind: str) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ReadError("GitHub Projects returned an unexpected field value")
    expected_type, value_key = {
        "TEXT": ("ProjectV2ItemFieldTextValue", "text"),
        "DATE": ("ProjectV2ItemFieldDateValue", "date"),
        "SINGLE_SELECT": ("ProjectV2ItemFieldSingleSelectValue", "name"),
    }[kind]
    typename = raw.get("__typename")
    if typename is None:
        return None
    if typename != expected_type:
        return None
    val = raw.get(value_key)
    if isinstance(val, str) and val.strip():
        return val.strip()
    return None


def _extract_content(raw_content: object) -> tuple[str, str | None, str, str, str | None, str | None]:
    if not isinstance(raw_content, dict):
        return "Unknown", None, "", "", None, None
    typename = raw_content.get("__typename")
    content_type = typename if isinstance(typename, str) and typename else "Unknown"
    content_id = raw_content.get("id") if _nonempty_str(raw_content.get("id")) else None
    title = raw_content.get("title").strip() if isinstance(raw_content.get("title"), str) else ""
    body = raw_content.get("body") if isinstance(raw_content.get("body"), str) else ""
    url = raw_content.get("url").strip() if _nonempty_str(raw_content.get("url")) else None
    issue_state = raw_content.get("state").strip() if _nonempty_str(raw_content.get("state")) else None
    return content_type, content_id, title, body, url, issue_state


def _synthesize_item_title(
    raw_title: object,
    values: Mapping[str, str],
    url: str | None,
    item_id: str,
) -> str:
    if isinstance(raw_title, str) and raw_title.strip():
        return raw_title.strip()
    task_key = values.get("task_key", "").strip()
    next_step = values.get("next_step", "").strip()
    issue_slug = ""
    if url:
        match = _GITHUB_ITEM_URL_RE.fullmatch(url)
        if match:
            prefix = "#" if match.group(3) == "issues" else "PR #"
            issue_slug = f"{match.group(1)}/{match.group(2)}{prefix}{match.group(4)}"
    if task_key and issue_slug:
        return f"{task_key}: {issue_slug}"
    if task_key and next_step:
        return f"{task_key}: {_truncate(next_step)}"
    if task_key:
        return task_key
    if issue_slug:
        return issue_slug
    if next_step:
        return _truncate(next_step)
    return f"GitHub item {item_id}"


def export_github_portfolio(
    *,
    portfolio_config_path: Path | None = None,
    graphql_runner: GitHubGraphQLRunner | None = None,
    output_path: Path | None = None,
    exported_at: str | None = None,
) -> dict[str, Any]:
    """Read-only export of every GitHub Project in portfolio.toml (strictly zero mutations)."""
    cfg_path = portfolio_config_path or default_portfolio_config_path()
    login, pin_cwd, destinations = _load_portfolio_config(cfg_path)

    def run_query(query: str, variables: JsonObject) -> JsonObject:
        _assert_readonly_query(query)
        if graphql_runner is not None:
            response = graphql_runner(query, variables)
        else:
            response = _gh_readonly_graphql(login, pin_cwd, query, variables)
        if not isinstance(response, dict):
            raise ReadError("GitHub read-only export returned a non-object response")
        errors = response.get("errors")
        if isinstance(errors, list) and errors:
            raise ReadError("GitHub read-only export returned GraphQL errors")
        data = response.get("data")
        if not isinstance(data, dict):
            raise ReadError("GitHub read-only export returned incomplete data")
        return data

    boards: list[dict[str, Any]] = []
    for dest in destinations:
        board_number: int = dest["number"]
        project_id: str = dest["project_id"]
        after: str | None = None
        seen_cursors: set[str] = set()
        seen_item_ids: set[str] = set()
        items: list[dict[str, Any]] = []
        board_title = f"GitHub Project #{board_number}"
        board_url = f"https://github.com/users/{login}/projects/{board_number}"
        board_public = False
        board_closed = False

        while True:
            data = run_query(
                _EXPORT_BOARD_QUERY,
                {"owner": login, "number": board_number, "after": after},
            )
            viewer = data.get("viewer")
            viewer_login = viewer.get("login") if isinstance(viewer, dict) else None
            if not isinstance(viewer_login, str) or viewer_login.casefold() != login.casefold():
                raise ConfigurationError("GitHub viewer does not match the configured portfolio login")

            user_obj = data.get("user")
            project = user_obj.get("projectV2") if isinstance(user_obj, dict) else None
            if not isinstance(project, dict):
                raise ConfigurationError(f"GitHub Project #{board_number} was not found")
            owner = project.get("owner")
            owner_login = owner.get("login") if isinstance(owner, dict) else None
            if (
                not isinstance(owner_login, str)
                or owner_login.casefold() != login.casefold()
                or project.get("id") != project_id
                or project.get("number") != board_number
            ):
                raise ConfigurationError(f"GitHub Project #{board_number} does not match pinned portfolio config")

            if _nonempty_str(project.get("title")):
                board_title = project["title"].strip()
            if _nonempty_str(project.get("url")):
                board_url = project["url"].strip()
            board_public = bool(project.get("public", False))
            board_closed = bool(project.get("closed", False))

            items_conn = project.get("items")
            if not isinstance(items_conn, dict):
                raise ReadError(f"GitHub Project #{board_number} returned incomplete items connection")
            nodes = items_conn.get("nodes")
            page_info = items_conn.get("pageInfo")
            if (
                not isinstance(nodes, list)
                or not isinstance(page_info, dict)
                or type(page_info.get("hasNextPage")) is not bool
            ):
                raise ReadError(f"GitHub Project #{board_number} returned an incomplete items page")

            for row in nodes:
                if not isinstance(row, dict):
                    raise ReadError("GitHub Projects returned a malformed item node")
                if row.get("isArchived") is True:
                    continue
                item_id = row.get("id")
                if not _nonempty_str(item_id):
                    raise ReadError("GitHub Projects returned an item without an ID")
                item_id = item_id.strip()
                if item_id in seen_item_ids:
                    raise ReadError(f"GitHub Project #{board_number} repeated item {item_id}")
                seen_item_ids.add(item_id)

                content_type, content_id, title, body, url, issue_state = _extract_content(row.get("content"))
                values: dict[str, str] = {}
                for field_key, (_field_name, field_kind) in _PM_GITHUB_FIELDS.items():
                    val = _extract_field_value(row.get(field_key), field_kind)
                    if val is not None:
                        values[field_key] = val

                items.append({
                    "item_id": item_id,
                    "content_type": content_type,
                    "content_id": content_id,
                    "title": title,
                    "body": body,
                    "url": url,
                    "issue_state": issue_state,
                    "values": values,
                })

            if not page_info["hasNextPage"]:
                break
            cursor = page_info.get("endCursor")
            if not _nonempty_str(cursor):
                raise ReadError(f"GitHub Project #{board_number} returned an incomplete pagination cursor")
            if cursor in seen_cursors:
                raise ReadError(f"GitHub Project #{board_number} returned a repeated pagination cursor")
            seen_cursors.add(cursor)
            after = cursor

        boards.append({
            "number": board_number,
            "project_id": project_id,
            "title": board_title,
            "url": board_url,
            "public": board_public,
            "closed": board_closed,
            "items": items,
        })

    export_data: dict[str, Any] = {
        "version": EXPORT_VERSION,
        "source": "github-projects",
        "mode": "live-readonly",
        "exported_at": exported_at or _utc_now_iso(),
        "login": login,
        "boards": boards,
    }
    if output_path is not None:
        write_private_json(output_path, export_data)
    return export_data


def export_from_portfolio_snapshot(
    snapshot_path: Path | None = None,
    *,
    output_path: Path | None = None,
    exported_at: str | None = None,
) -> dict[str, Any]:
    """Build an offline migration export from ~/.local/state/pm-flow/portfolio.json."""
    path = Path(snapshot_path).expanduser() if snapshot_path is not None else default_portfolio_snapshot_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigurationError(f"Portfolio snapshot not found: {path}") from None
    except (OSError, ValueError):
        raise ConfigurationError(f"Could not read portfolio snapshot JSON: {path}") from None
    if (
        not isinstance(raw, dict)
        or raw.get("version") != 1
        or not _nonempty_str(raw.get("login"))
        or not isinstance(raw.get("boards"), dict)
    ):
        raise ConfigurationError("Portfolio snapshot has an invalid schema")

    login = raw["login"].strip()
    raw_boards = raw["boards"]
    board_entries: list[tuple[int, str, dict[str, Any]]] = []
    for project_id, entry in raw_boards.items():
        if not isinstance(project_id, str) or not isinstance(entry, dict) or type(entry.get("number")) is not int:
            raise ConfigurationError("Portfolio snapshot contains an invalid board entry")
        board_entries.append((entry["number"], project_id, entry))
    board_entries.sort(key=lambda pair: (pair[0], pair[1]))

    boards: list[dict[str, Any]] = []
    for number, project_id, entry in board_entries:
        board_title = (
            entry["title"].strip()
            if isinstance(entry.get("title"), str) and entry["title"].strip()
            else f"GitHub Project #{number}"
        )
        board_url = (
            entry["url"].strip()
            if isinstance(entry.get("url"), str) and entry["url"].strip()
            else f"https://github.com/users/{login}/projects/{number}"
        )
        raw_items = entry.get("items")
        if not isinstance(raw_items, dict):
            raise ConfigurationError(f"Portfolio snapshot board #{number} has invalid items")

        items: list[dict[str, Any]] = []
        for item_id in sorted(raw_items):
            record = raw_items[item_id]
            if not isinstance(record, dict):
                continue
            if record.get("archived") or record.get("missing"):
                continue
            raw_values = record.get("values") or {}
            values: dict[str, str] = {}
            if isinstance(raw_values, dict):
                for field_key in _ALL_PM_FIELDS:
                    val = raw_values.get(field_key)
                    if isinstance(val, str) and val.strip():
                        values[field_key] = val.strip()

            issue_url = record.get("issue").strip() if _nonempty_str(record.get("issue")) else None
            content_type = "Issue" if issue_url else "DraftIssue"
            content_id = record.get("content_id") if _nonempty_str(record.get("content_id")) else None
            issue_state = record.get("issue_state") if _nonempty_str(record.get("issue_state")) else None
            body = record.get("body") if isinstance(record.get("body"), str) else ""
            title = _synthesize_item_title(record.get("title"), values, issue_url, item_id)

            items.append({
                "item_id": item_id,
                "content_type": content_type,
                "content_id": content_id,
                "title": title,
                "body": body,
                "url": issue_url,
                "issue_state": issue_state,
                "values": values,
            })

        boards.append({
            "number": number,
            "project_id": project_id,
            "title": board_title,
            "url": board_url,
            "items": items,
        })

    export_data: dict[str, Any] = {
        "version": EXPORT_VERSION,
        "source": "github-projects",
        "mode": "portfolio-snapshot",
        "exported_at": exported_at or _utc_now_iso(),
        "login": login,
        "boards": boards,
    }
    if output_path is not None:
        write_private_json(output_path, export_data)
    return export_data


def load_export(path: Path) -> dict[str, Any]:
    source = Path(path).expanduser()
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigurationError(f"Export file not found: {source}") from None
    except (OSError, ValueError):
        raise ConfigurationError(f"Could not read export JSON: {source}") from None
    _validate_export(data)
    return data


def _validate_export(export_data: Mapping[str, Any]) -> None:
    if (
        not isinstance(export_data, Mapping)
        or export_data.get("version") != EXPORT_VERSION
        or export_data.get("source") != "github-projects"
        or not isinstance(export_data.get("boards"), list)
    ):
        raise ConfigurationError("Invalid GitHub Projects migration export format")


def normalize_pm_state(raw_state: str | None) -> tuple[str, str | None]:
    """Normalize a GitHub Projects PM state label or English alias to a canonical PM state key."""
    if raw_state is None or not isinstance(raw_state, str) or not raw_state.strip():
        return "pending", "Empty state defaulted to 'pending'"
    folded = raw_state.strip().casefold()
    canonical = _STATE_ALIASES.get(folded)
    if canonical is not None:
        return canonical, None
    return "pending", f"Unknown state {raw_state!r} defaulted to 'pending'"


def _empty_manifest(team_id: str | None = None, account: str | None = None) -> dict[str, Any]:
    return {
        "version": MANIFEST_VERSION,
        "source": "github-projects",
        "target": "linear",
        "team_id": team_id,
        "account": account,
        "updated_at": None,
        "projects": {},
        "items": {},
    }


def load_manifest(manifest_path: Path | None, *, team_id: str | None = None) -> dict[str, Any]:
    if manifest_path is None:
        return _empty_manifest(team_id=team_id)
    path = Path(manifest_path).expanduser()
    if not path.exists():
        return _empty_manifest(team_id=team_id)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ConfigurationError(f"Could not read migration manifest: {path}") from None
    if (
        not isinstance(raw, dict)
        or raw.get("version") != MANIFEST_VERSION
        or not isinstance(raw.get("projects"), dict)
        or not isinstance(raw.get("items"), dict)
    ):
        raise ConfigurationError(f"Invalid migration manifest format: {path}")
    manifest_team = raw.get("team_id")
    if team_id and manifest_team and manifest_team != team_id:
        raise ConfigurationError(
            f"Migration manifest belongs to Linear team {manifest_team!r}, not {team_id!r}"
        )
    return {
        "version": MANIFEST_VERSION,
        "source": raw.get("source", "github-projects"),
        "target": raw.get("target", "linear"),
        "team_id": manifest_team or team_id,
        "account": raw.get("account"),
        "updated_at": raw.get("updated_at"),
        "projects": dict(raw["projects"]),
        "items": dict(raw["items"]),
    }


def generate_tasks_toml_snippet(
    *,
    team_id: str,
    account: str = "linear-workspace",
    api_key_env: str = "LINEAR_API_KEY",
    board_url: str | None = None,
    destination_id: str = "linear-personal",
    github_login: str | None = None,
) -> str:
    """Generate a valid tasks.toml cutover snippet switching default provider to Linear."""
    lines = [
        "# Cutover snippet generated by `pm migrate github-to-linear`",
        "# GitHub Projects remains untouched as a read-only backup.",
        f"destination = {json.dumps(destination_id)}",
        'personal_roots = ["~/projects"]',
        'excluded_roots = ["~/projects-work", "~/vscode-work"]',
        'categories = ["research", "personal-ops"]',
        "allowed_links = []",
        "",
        "[[destinations]]",
        f"id = {json.dumps(destination_id)}",
        'profile = "personal"',
        'provider = "linear"',
        "version = 1",
        f"account = {json.dumps(account)}",
        f"target = {json.dumps(team_id)}",
    ]
    if board_url:
        lines.append(f"board_url = {json.dumps(board_url)}")
    lines.extend([
        "",
        "[destinations.options]",
        f"api_key_env = {json.dumps(api_key_env)}",
        "auto_archive_days = 14",
        "",
        "# Untouched backup destination (GitHub Projects remains read-only):",
        "# [[destinations]]",
        '# id = "github-personal-backup"',
        '# profile = "personal"',
        '# provider = "github-projects"',
        "# version = 1",
        f"# account = {json.dumps(github_login or 'your-github-login')}",
        '# target = "PVT_..."',
    ])
    return "\n".join(lines) + "\n"


def _validate_done_flags(*, archive_done: bool, skip_done: bool) -> None:
    if archive_done and skip_done:
        raise TaskError(
            "invalid_options",
            "Options --archive-done and --skip-done are mutually exclusive.",
        )


def plan_github_to_linear(
    export_data: Mapping[str, Any],
    *,
    team_id: str,
    account: str = "linear-workspace",
    api_key_env: str = "LINEAR_API_KEY",
    board_url: str | None = None,
    manifest_path: Path | None = None,
    manifest: Mapping[str, Any] | None = None,
    existing_linear_active: int = 0,
    archive_done: bool = False,
    skip_done: bool = False,
    include_empty_boards: bool = False,
) -> dict[str, Any]:
    """Pure read-only planner for migrating exported GitHub Projects boards to Linear."""
    _validate_export(export_data)
    _validate_done_flags(archive_done=archive_done, skip_done=skip_done)
    if not _nonempty_str(team_id):
        raise ConfigurationError("Linear team_id must be a non-empty string")
    if type(existing_linear_active) is not int or existing_linear_active < 0:
        raise ConfigurationError("existing_linear_active must be a non-negative integer")

    loaded_manifest = (
        dict(manifest) if manifest is not None else load_manifest(manifest_path, team_id=team_id.strip())
    )
    existing_items = loaded_manifest.get("items") or {}
    existing_projects = loaded_manifest.get("projects") or {}

    boards = export_data["boards"]
    counts_by_state: dict[str, int] = {state_key: 0 for state_key in STATES}
    warnings: list[str] = []
    if export_data.get("mode") == "portfolio-snapshot":
        warnings.append(
            "Export was built from offline portfolio.json snapshot; run live read-only export for full GitHub titles and bodies."
        )

    projects_to_ensure: list[dict[str, Any]] = []
    actions: list[dict[str, Any]] = []
    items_total = 0
    items_to_create = 0
    items_to_create_active = 0
    items_to_archive_after_create = 0
    items_skipped_done = 0
    items_skipped_existing = 0

    for board in boards:
        board_number = int(board["number"])
        board_title = (
            board.get("title").strip()
            if isinstance(board.get("title"), str) and board["title"].strip()
            else f"GitHub Project #{board_number}"
        )
        board_items = board.get("items") or []
        board_create_count = 0

        for item in board_items:
            items_total += 1
            item_id = str(item["item_id"])
            values = item.get("values") or {}
            pm_state, state_note = normalize_pm_state(values.get("state"))
            counts_by_state[pm_state] += 1
            if state_note:
                warnings.append(f"Project #{board_number} item {item_id}: {state_note}")

            raw_followup = values.get("followup_on")
            due_date: str | None = None
            if raw_followup:
                if _is_valid_iso_date(raw_followup):
                    due_date = raw_followup
                else:
                    warnings.append(
                        f"Project #{board_number} item {item_id}: ignoring non-ISO followup_on {raw_followup!r} for Linear dueDate"
                    )

            item_key = f"{board_number}:{item_id}"
            marker = source_marker(board_number, item_id)
            title = _synthesize_item_title(item.get("title"), values, item.get("url"), item_id)

            if item_key in existing_items:
                action_kind = "skip_existing"
                items_skipped_existing += 1
            elif skip_done and pm_state == "done":
                action_kind = "skip_done"
                items_skipped_done += 1
            elif archive_done and pm_state == "done":
                action_kind = "create_and_archive"
                items_to_create += 1
                items_to_archive_after_create += 1
                board_create_count += 1
            else:
                action_kind = "create"
                items_to_create += 1
                items_to_create_active += 1
                board_create_count += 1

            actions.append({
                "board_number": board_number,
                "board_title": board_title,
                "item_id": item_id,
                "task_key": values.get("task_key"),
                "title": title,
                "state": pm_state,
                "action": action_kind,
                "source_marker": marker,
                "due_date": due_date,
                "note": state_note,
            })

        if board_create_count > 0 or include_empty_boards:
            projects_to_ensure.append({
                "board_number": board_number,
                "github_project_id": board.get("project_id"),
                "title": board_title,
                "item_count": len(board_items),
                "items_to_create": board_create_count,
                "in_manifest": str(board_number) in existing_projects,
            })

    projected_active_issues = existing_linear_active + items_to_create_active
    exceeds_free_tier_limit = projected_active_issues > FREE_TIER_ISSUE_LIMIT
    if exceeds_free_tier_limit:
        warnings.append(
            f"Projected active issues ({projected_active_issues}) exceed Linear Free tier limit "
            f"({FREE_TIER_ISSUE_LIMIT}). Use --archive-done or --skip-done, or pass --allow-over-free-limit."
        )
    elif projected_active_issues >= FREE_TIER_WARNING_THRESHOLD:
        warnings.append(
            f"Projected active issues ({projected_active_issues}/{FREE_TIER_ISSUE_LIMIT}) "
            "are approaching the Linear Free tier limit."
        )

    snippet = generate_tasks_toml_snippet(
        team_id=team_id.strip(),
        account=account.strip() or "linear-workspace",
        api_key_env=api_key_env,
        board_url=board_url,
        github_login=export_data.get("login") if isinstance(export_data.get("login"), str) else None,
    )

    return {
        "dry_run": True,
        "boards_total": len(boards),
        "projects_to_ensure": projects_to_ensure,
        "items_total": items_total,
        "items_to_create": items_to_create,
        "items_to_create_active": items_to_create_active,
        "items_to_archive_after_create": items_to_archive_after_create,
        "items_skipped_done": items_skipped_done,
        "items_skipped_existing": items_skipped_existing,
        "counts_by_state": counts_by_state,
        "existing_linear_active": existing_linear_active,
        "projected_active_issues": projected_active_issues,
        "free_tier_limit": FREE_TIER_ISSUE_LIMIT,
        "exceeds_free_tier_limit": exceeds_free_tier_limit,
        "warnings": warnings,
        "tasks_toml_snippet": snippet,
        "actions": actions,
    }


def _strip_existing_meta_block(text: str) -> str:
    idx = text.find("<!-- pm-flow:meta:v1")
    return text[:idx].rstrip() if idx != -1 else text.strip()


def _build_issue_description(
    *,
    board_number: int,
    board_title: str,
    board_url: str | None,
    item: Mapping[str, Any],
    marker: str,
    pm_state: str,
) -> tuple[str, dict[str, str], str | None]:
    raw_body = item.get("body") if isinstance(item.get("body"), str) else ""
    body_text = _strip_existing_meta_block(raw_body)
    item_url = item.get("url").strip() if _nonempty_str(item.get("url")) else None

    origin_lines = [f"Origen GitHub: Project #{board_number} ({board_title})"]
    if item_url:
        origin_lines.append(f"GitHub URL: {item_url}")
    elif board_url:
        origin_lines.append(f"GitHub URL: {board_url}")

    marker_lines = [marker]
    if item_url and item_url.startswith("https://"):
        marker_lines.append(f"<!-- pm-flow:linked-issue:{item_url} -->")

    sections: list[str] = []
    if body_text:
        sections.append(body_text)
    sections.append("\n".join(origin_lines))
    sections.append("\n".join(marker_lines))
    user_body = "\n\n".join(sections)

    raw_values = item.get("values") or {}
    normalized_values: dict[str, str] = {}
    for field_key in FIELDS:
        val = raw_values.get(field_key)
        if isinstance(val, str) and val.strip():
            normalized_values[field_key] = val.strip()
    normalized_values["state"] = STATE_NAMES[pm_state]
    normalized_values["publication"] = CONFIRMED

    raw_followup = normalized_values.get("followup_on")
    due_date = raw_followup if _is_valid_iso_date(raw_followup) else None

    description = render_description(user_body, normalized_values)
    return description, normalized_values, due_date


def _build_project_description(
    *,
    board_number: int,
    board_title: str,
    board_url: str | None,
    skipped_done_count: int,
) -> str:
    lines = [f"Origen GitHub: Project #{board_number} ({board_title})"]
    if board_url:
        lines.append(f"GitHub Project URL: {board_url}")
    if skipped_done_count > 0:
        lines.append(f"Ítems terminados omitidos en la migración (--skip-done): {skipped_done_count}")
    return "\n".join(lines)


def apply_github_to_linear(
    export_data: Mapping[str, Any],
    tracker: LinearTracker,
    manifest_path: Path,
    *,
    archive_done: bool = False,
    skip_done: bool = False,
    allow_over_free_limit: bool = False,
    dry_run: bool = True,
    include_empty_boards: bool = False,
) -> dict[str, Any]:
    """Idempotently and resumably duplicate exported GitHub Projects boards and items into Linear."""
    _validate_export(export_data)
    _validate_done_flags(archive_done=archive_done, skip_done=skip_done)

    manifest_file = Path(manifest_path).expanduser()
    if dry_run:
        return plan_github_to_linear(
            export_data,
            team_id=tracker._config.team_id,
            account=tracker._config.account,
            api_key_env=tracker._config.api_key_env,
            board_url=tracker._config.board_url,
            manifest_path=manifest_file,
            existing_linear_active=0,
            archive_done=archive_done,
            skip_done=skip_done,
            include_empty_boards=include_empty_boards,
        )

    board = tracker.verify()
    existing_linear_active = int(board.metadata.get("active_issue_count", 0))
    resolved_account = str(board.metadata.get("organization_url_key") or tracker._config.account)
    manifest = load_manifest(manifest_file, team_id=board.id)
    manifest["team_id"] = board.id
    manifest["account"] = resolved_account

    plan = plan_github_to_linear(
        export_data,
        team_id=board.id,
        account=resolved_account,
        api_key_env=tracker._config.api_key_env,
        board_url=board.url,
        manifest=manifest,
        existing_linear_active=existing_linear_active,
        archive_done=archive_done,
        skip_done=skip_done,
        include_empty_boards=include_empty_boards,
    )

    if plan["exceeds_free_tier_limit"] and not allow_over_free_limit:
        raise TaskError(
            "free_tier_limit_exceeded",
            (
                f"Projected active Linear issues ({plan['projected_active_issues']}) exceed the "
                f"Linear Free limit ({FREE_TIER_ISSUE_LIMIT}). Use --archive-done or --skip-done, "
                "or pass --allow-over-free-limit for paid workspaces."
            ),
        )

    projects_ensured = 0
    created = 0
    archived = 0
    skipped_existing = 0
    skipped_done = 0

    for gh_board in export_data["boards"]:
        board_number = int(gh_board["number"])
        board_title = (
            gh_board.get("title").strip()
            if isinstance(gh_board.get("title"), str) and gh_board["title"].strip()
            else f"GitHub Project #{board_number}"
        )
        board_url = gh_board.get("url").strip() if _nonempty_str(gh_board.get("url")) else None
        board_items = gh_board.get("items") or []

        pending_items: list[tuple[Mapping[str, Any], str, str]] = []
        board_skipped_done = 0
        for item in board_items:
            item_id = str(item["item_id"])
            item_key = f"{board_number}:{item_id}"
            values = item.get("values") or {}
            pm_state, _ = normalize_pm_state(values.get("state"))
            if item_key in manifest["items"]:
                skipped_existing += 1
                continue
            if skip_done and pm_state == "done":
                skipped_done += 1
                board_skipped_done += 1
                continue
            pending_items.append((item, item_id, pm_state))

        if not pending_items and not include_empty_boards:
            continue

        project_desc = _build_project_description(
            board_number=board_number,
            board_title=board_title,
            board_url=board_url,
            skipped_done_count=board_skipped_done,
        )
        project = tracker.ensure_project(board_title, description=project_desc)
        projects_ensured += 1
        manifest["projects"][str(board_number)] = {
            "board_number": board_number,
            "github_project_id": gh_board.get("project_id"),
            "title": board_title,
            "linear_project_id": project.id,
            "linear_project_url": project.url,
        }
        manifest["updated_at"] = _utc_now_iso()
        write_private_json(manifest_file, manifest)

        for item, item_id, pm_state in pending_items:
            item_key = f"{board_number}:{item_id}"
            marker = source_marker(board_number, item_id)
            values = item.get("values") or {}

            existing_matches = tracker.find_by_source_marker(marker)
            if existing_matches:
                existing = existing_matches[0]
                is_archived = bool(existing.get("archivedAt"))
                if (
                    archive_done
                    and pm_state == "done"
                    and not is_archived
                    and tracker.archive_issue(existing["id"])
                ):
                    is_archived = True
                    archived += 1
                existing_proj = existing.get("project")
                existing_proj_id = (
                    existing_proj.get("id")
                    if isinstance(existing_proj, dict) and _nonempty_str(existing_proj.get("id"))
                    else project.id
                )
                manifest["items"][item_key] = {
                    "board_number": board_number,
                    "item_id": item_id,
                    "task_key": values.get("task_key"),
                    "linear_project_id": existing_proj_id,
                    "linear_issue_id": existing["id"],
                    "linear_identifier": existing.get("identifier"),
                    "linear_url": existing.get("url"),
                    "archived": is_archived,
                    "migrated_at": _utc_now_iso(),
                }
                manifest["updated_at"] = _utc_now_iso()
                write_private_json(manifest_file, manifest)
                skipped_existing += 1
                continue

            title = _synthesize_item_title(item.get("title"), values, item.get("url"), item_id)
            description, normalized_values, due_date = _build_issue_description(
                board_number=board_number,
                board_title=board_title,
                board_url=board_url,
                item=item,
                marker=marker,
                pm_state=pm_state,
            )
            created_issue = tracker.create_issue(
                title,
                description,
                project_id=project.id,
                state_name=pm_state,
                due_date=due_date,
            )
            was_archived = False
            if archive_done and pm_state == "done":
                was_archived = tracker.archive_issue(created_issue["id"])
                if was_archived:
                    archived += 1

            manifest["items"][item_key] = {
                "board_number": board_number,
                "item_id": item_id,
                "task_key": normalized_values.get("task_key"),
                "linear_project_id": project.id,
                "linear_issue_id": created_issue["id"],
                "linear_identifier": created_issue.get("identifier"),
                "linear_url": created_issue.get("url"),
                "archived": was_archived,
                "migrated_at": _utc_now_iso(),
            }
            manifest["updated_at"] = _utc_now_iso()
            write_private_json(manifest_file, manifest)
            created += 1

    return {
        "dry_run": False,
        "projects_ensured": projects_ensured,
        "created": created,
        "archived": archived,
        "skipped_existing": skipped_existing,
        "skipped_done": skipped_done,
        "manifest_path": str(manifest_file),
        "tasks_toml_snippet": plan["tasks_toml_snippet"],
        "active_issue_count_before": existing_linear_active,
        "projected_active_issues": existing_linear_active + (created - archived),
    }


def _print_export_summary(result: Mapping[str, Any], output_path: Path | None) -> None:
    boards = result.get("boards") or []
    item_count = sum(len(b.get("items") or []) for b in boards)
    print(
        f"Exported {len(boards)} board(s) and {item_count} item(s) "
        f"(mode={result.get('mode')}, login={result.get('login')})"
    )
    if output_path is not None:
        print(f"Saved export: {output_path}")


def _print_plan_summary(plan: Mapping[str, Any]) -> None:
    print(f"Migration plan (dry_run={plan['dry_run']}):")
    print(
        f"  Boards: {plan['boards_total']} "
        f"(Linear projects to ensure: {len(plan['projects_to_ensure'])})"
    )
    print(
        f"  Items: {plan['items_total']} total | "
        f"{plan['items_to_create']} to create "
        f"({plan['items_to_create_active']} active, {plan['items_to_archive_after_create']} archive-after-create) | "
        f"{plan['items_skipped_existing']} existing | {plan['items_skipped_done']} skipped-done"
    )
    print(
        f"  Linear Free quota: {plan['projected_active_issues']} / {plan['free_tier_limit']} active "
        f"(existing: {plan['existing_linear_active']})"
    )
    for warning in plan.get("warnings") or []:
        print(f"  WARN: {warning}")


def _print_apply_summary(result: Mapping[str, Any]) -> None:
    if result.get("dry_run"):
        _print_plan_summary(result)
        print("Dry-run only: pass --apply to execute writes to Linear (GitHub Projects is never modified).")
        return
    print("Migration applied to Linear (GitHub Projects left untouched):")
    print(
        f"  Projects ensured: {result['projects_ensured']} | "
        f"Created: {result['created']} | Archived: {result['archived']} | "
        f"Skipped existing: {result['skipped_existing']} | Skipped done: {result['skipped_done']}"
    )
    print(
        f"  Active issues: {result['active_issue_count_before']} -> {result['projected_active_issues']}"
    )
    print(f"  Manifest: {result['manifest_path']}")


def dispatch_cli(args) -> None:
    """CLI handler for `pm migrate github-to-linear {export,plan,apply}`."""
    machine = bool(getattr(args, "json_output", False))
    action = getattr(args, "migrate_action", None)
    try:
        if action == "export":
            output_path = Path(args.output).expanduser() if args.output else None
            if args.from_portfolio_snapshot is not None:
                snap = Path(args.from_portfolio_snapshot).expanduser() if args.from_portfolio_snapshot else None
                result = export_from_portfolio_snapshot(snap, output_path=output_path)
            else:
                cfg = Path(args.portfolio_config).expanduser() if args.portfolio_config else None
                result = export_github_portfolio(portfolio_config_path=cfg, output_path=output_path)
            if machine:
                payload = {"ok": True, **result}
                if output_path is not None:
                    payload["output_path"] = str(output_path)
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                _print_export_summary(result, output_path)
            return

        if action == "plan":
            export_data = load_export(Path(args.source))
            manifest_path = Path(args.manifest).expanduser() if args.manifest else default_manifest_path()
            result = plan_github_to_linear(
                export_data,
                team_id=args.team_id,
                account=args.account,
                api_key_env=args.api_key_env,
                manifest_path=manifest_path,
                archive_done=bool(args.archive_done),
                skip_done=bool(args.skip_done),
            )
            if machine:
                print(json.dumps({"ok": True, **result}, ensure_ascii=False, indent=2))
            else:
                _print_plan_summary(result)
            return

        if action == "apply":
            export_data = load_export(Path(args.source))
            manifest_path = Path(args.manifest).expanduser() if args.manifest else default_manifest_path()
            config = LinearConfig(
                account=args.account,
                team_id=args.team_id,
                api_key_env=args.api_key_env,
            )
            tracker = LinearTracker(config)
            result = apply_github_to_linear(
                export_data,
                tracker,
                manifest_path,
                archive_done=bool(args.archive_done),
                skip_done=bool(args.skip_done),
                allow_over_free_limit=bool(args.allow_over_free_limit),
                dry_run=not bool(args.apply),
            )
            if machine:
                print(json.dumps({"ok": True, **result}, ensure_ascii=False, indent=2))
            else:
                _print_apply_summary(result)
            return

        raise TaskError("unknown_command", f"Unknown migration action: {action!r}")
    except TaskError as exc:
        code, message = exc.code, redact_secrets(str(exc))
    except ConfigurationError as exc:
        code, message = "migration_configuration", redact_secrets(str(exc))
    except ReadError as exc:
        code, message = "migration_read_error", redact_secrets(str(exc))
    except (OSError, ValueError) as exc:
        code, message = "migration_error", redact_secrets(str(exc))

    if machine:
        print(json.dumps({"ok": False, "error": {"code": code, "message": message}}, ensure_ascii=False))
    else:
        print(f"ERROR ({code}): {message}", file=sys.stderr)
    raise SystemExit(1)
