"""Linear GraphQL tracking provider for PM Flow (stdlib only)."""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Any
from urllib.parse import urlsplit

from pmflow.task_policy import TrackingDestination
from pmflow.task_provider import (
    FIELDS,
    Board,
    ConcurrentEdit,
    ConfigurationError,
    Item,
    ItemPage,
    ItemUnavailable,
    MutationUncertain,
    ProjectField,
    ProviderConnection,
    ReadError,
    TrackingTransport,
)
from pmflow.task_store import STATES

LINEAR_API_URL = "https://api.linear.app/graphql"
LINEAR_API_TIMEOUT = 20
FREE_TIER_ISSUE_LIMIT = 250
FREE_TIER_WARNING_THRESHOLD = 200
DRAFT_CONTENT_TYPE = "LinearIssue"
INCOMPLETE = "Incompleta"
CONFIRMED = "Confirmada"

STATE_NAMES = MappingProxyType({
    "pending": "Pendiente",
    "in_progress": "En curso",
    "in_review": "En revisión",
    "blocked": "Bloqueada",
    "paused": "Pausada",
    "done": "Terminada",
})
_STATE_KEY_BY_LABEL = MappingProxyType({label: key for key, label in STATE_NAMES.items()})
_MANAGED_FIELDS = (*FIELDS, "publication")
_DATE_FIELDS = frozenset({"started_on", "progressed_on", "followup_on", "pause_review_on", "closed_on"})
_FIELD_DATA_TYPES = MappingProxyType({
    "task_key": "TEXT",
    "next_step": "TEXT",
    "blocker": "TEXT",
    "unblock": "TEXT",
    "pause_reason": "TEXT",
    "evidence": "TEXT",
    "started_on": "DATE",
    "progressed_on": "DATE",
    "followup_on": "DATE",
    "pause_review_on": "DATE",
    "closed_on": "DATE",
    "state": "SINGLE_SELECT",
    "publication": "SINGLE_SELECT",
})

_ALLOWED_OPTIONS = frozenset({"api_key_env", "state_map", "default_project", "auto_archive_days"})
_SECRET_OPTION_KEYS = frozenset({"api_key", "token", "secret", "password"})
_ENV_VAR_NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_REDACT_LINEAR_KEY = re.compile(r"lin_api_[A-Za-z0-9_-]+")
_REDACT_BEARER = re.compile(r"(?i)Bearer\s+[A-Za-z0-9._-]+")
_GITHUB_ISSUE_URL = re.compile(r"^https://github\.com/([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+)/issues/([1-9][0-9]*)$")

_META_START = "<!-- pm-flow:meta:v1"
_META_RE = re.compile(r"<!--\s*pm-flow:meta:v1\s*\n(.*?)\n-->", re.DOTALL)
_LINKED_ISSUE_RE = re.compile(r"^<!--\s*pm-flow:linked-issue:(\S+)\s*-->$", re.MULTILINE)

_COMMON_STATE_NAMES: Mapping[str, tuple[str, ...]] = MappingProxyType({
    "pending": ("todo", "to do", "pendiente"),
    "in_progress": ("in progress", "en curso"),
    "in_review": ("in review", "en revisión", "en revision"),
    "blocked": ("blocked", "bloqueada"),
    "paused": ("paused", "pausada", "backlog"),
    "done": ("done", "terminada", "completed"),
})
_FALLBACK_STATE_TYPES: Mapping[str, tuple[str, ...]] = MappingProxyType({
    "pending": ("unstarted", "backlog"),
    "in_progress": ("started",),
    "in_review": ("started",),
    "blocked": ("started", "unstarted", "backlog"),
    "paused": ("backlog", "unstarted"),
    "done": ("completed",),
})
_TYPE_TO_PM_STATE: Mapping[str, str] = MappingProxyType({
    "unstarted": "pending",
    "started": "in_progress",
    "completed": "done",
    "backlog": "paused",
    "canceled": "done",
})
_VALID_PROJECT_HEALTH = frozenset({"onTrack", "atRisk", "offTrack"})
_MAX_COUNT_PAGES = 3
_SUMMARY_BULLETS = (
    ("next_step", "Próximo paso"),
    ("blocker", "Bloqueo"),
    ("unblock", "Desbloqueo"),
    ("pause_reason", "Motivo de pausa"),
    ("evidence", "Evidencia"),
)

JsonObject = dict[str, Any]
Requester = Callable[[str, JsonObject, str], JsonObject]

_ISSUE_FIELDS = """
    id identifier title description url dueDate archivedAt
    completedAt canceledAt updatedAt
    state { id name type }
    project { id name }
"""

_VERIFY_QUERY = """
    query PMLinearVerify($teamId: String!) {
      viewer { id name email }
      team(id: $teamId) {
        id key name
        organization { id urlKey name }
        states { nodes { id name type } }
      }
    }
"""

_ACTIVE_ISSUES_COUNT_QUERY = """
    query PMLinearActiveCount($after: String) {
      issues(filter: { archivedAt: { null: true } }, first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes { id }
      }
    }
"""

_TEAM_ISSUES_QUERY = f"""
    query PMLinearTeamIssues($teamId: String!, $after: String, $includeArchived: Boolean!) {{
      team(id: $teamId) {{
        issues(first: 50, after: $after, includeArchived: $includeArchived) {{
          pageInfo {{ hasNextPage endCursor }}
          nodes {{ {_ISSUE_FIELDS} }}
        }}
      }}
    }}
"""

_ISSUE_BY_ID_QUERY = f"""
    query PMLinearIssue($id: String!) {{
      issue(id: $id) {{
        {_ISSUE_FIELDS}
        team {{ id }}
      }}
    }}
"""

_ISSUE_CREATE_MUTATION = f"""
    mutation PMLinearIssueCreate($input: IssueCreateInput!) {{
      issueCreate(input: $input) {{
        success
        issue {{ {_ISSUE_FIELDS} }}
      }}
    }}
"""

_ISSUE_UPDATE_MUTATION = f"""
    mutation PMLinearIssueUpdate($id: String!, $input: IssueUpdateInput!) {{
      issueUpdate(id: $id, input: $input) {{
        success
        issue {{ {_ISSUE_FIELDS} }}
      }}
    }}
"""

_ISSUE_ARCHIVE_MUTATION = """
    mutation PMLinearIssueArchive($id: String!) {
      issueArchive(id: $id) {
        success
      }
    }
"""

_TEAM_PROJECTS_QUERY = """
    query PMLinearTeamProjects($teamId: String!, $after: String) {
      team(id: $teamId) {
        projects(first: 50, after: $after) {
          pageInfo { hasNextPage endCursor }
          nodes { id name state url description }
        }
      }
    }
"""

_PROJECT_CREATE_MUTATION = """
    mutation PMLinearProjectCreate($input: ProjectCreateInput!) {
      projectCreate(input: $input) {
        success
        project { id name state url description }
      }
    }
"""

_PROJECT_UPDATE_CREATE_MUTATION = """
    mutation PMLinearProjectUpdateCreate($input: ProjectUpdateCreateInput!) {
      projectUpdateCreate(input: $input) {
        success
        projectUpdate { id body health url createdAt }
      }
    }
"""


@dataclass(frozen=True)
class LinearConfig:
    account: str
    team_id: str
    api_key_env: str = "LINEAR_API_KEY"
    board_url: str | None = None
    state_map: Mapping[str, str] = field(default_factory=dict)
    default_project: str | None = None
    auto_archive_days: int = 14

    def signature_identity(self) -> tuple[object, ...]:
        return (
            "linear",
            self.account.casefold(),
            self.team_id,
            tuple(sorted(self.state_map.items())),
        )


@dataclass(frozen=True)
class LinearProject:
    id: str
    name: str
    state: str
    url: str | None = None
    description: str = ""


def _nonempty_string(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def redact_secrets(text: str, *, extra_secret: str | None = None) -> str:
    """Remove Linear API keys and Bearer tokens from any diagnostic text."""
    result = text
    if extra_secret:
        result = result.replace(extra_secret, "[REDACTED]")
    result = _REDACT_LINEAR_KEY.sub("lin_api_[REDACTED]", result)
    result = _REDACT_BEARER.sub("Bearer [REDACTED]", result)
    return result


def _validate_https_url(value: str, *, required_host: str | None = None) -> str:
    if not isinstance(value, str) or not value or any(ch.isspace() or ord(ch) < 32 for ch in value):
        raise ValueError("URL must be a clean HTTPS string")
    parts = urlsplit(value)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.netloc != parts.hostname
        or parts.query
        or parts.fragment
        or "\\" in parts.path
        or any(segment in (".", "..") for segment in parts.path.split("/"))
    ):
        raise ValueError("URL must be a canonical HTTPS URL without credentials, query or fragment")
    hostname = parts.hostname.lower()
    if required_host is not None and hostname != required_host:
        raise ValueError(f"URL hostname must be {required_host}")
    path = parts.path.rstrip("/") if parts.path and parts.path != "/" else parts.path
    return f"https://{hostname}{path}"


def validate_linear_destination(route: TrackingDestination) -> None:
    """Validate Linear destination configuration from tasks.toml."""
    if not _nonempty_string(route.target):
        raise ValueError("Linear destination requires a non-empty team ID in 'target'")
    if not _nonempty_string(route.account):
        raise ValueError("Linear destination requires a non-empty workspace identifier in 'account'")
    if route.board_url is not None:
        _validate_https_url(route.board_url, required_host="linear.app")
    options = route.options if route.options is not None else {}
    if not isinstance(options, Mapping):
        raise TypeError("Linear destination options must be a mapping")
    for key in options:
        if not isinstance(key, str):
            raise TypeError("Linear destination option keys must be strings")
        if key not in _ALLOWED_OPTIONS:
            lowered = key.lower()
            if lowered in _SECRET_OPTION_KEYS or any(
                secret in lowered for secret in _SECRET_OPTION_KEYS
            ):
                raise ValueError(
                    f"Secret option {key!r} is forbidden in tasks.toml; configure 'api_key_env' instead"
                )
            raise ValueError(f"Unknown Linear destination option: {key!r}")
    api_key_env = options.get("api_key_env", "LINEAR_API_KEY")
    if not isinstance(api_key_env, str) or not _ENV_VAR_NAME.fullmatch(api_key_env):
        raise ValueError("Option 'api_key_env' must match ^[A-Z][A-Z0-9_]{0,63}$")
    state_map = options.get("state_map")
    if state_map is not None:
        if not isinstance(state_map, Mapping):
            raise ValueError("Option 'state_map' must be a mapping of PM states to Linear state names")
        for state_key, state_name in state_map.items():
            if state_key not in STATES or not _nonempty_string(state_name):
                raise ValueError(f"Invalid state_map entry: {state_key!r}")
    default_project = options.get("default_project")
    if default_project is not None and not _nonempty_string(default_project):
        raise ValueError("Option 'default_project' must be a non-empty string")
    auto_archive_days = options.get("auto_archive_days", 14)
    if type(auto_archive_days) is not int or auto_archive_days < 1:
        raise ValueError("Option 'auto_archive_days' must be an integer >= 1")


def parse_linear_config(route: TrackingDestination) -> LinearConfig:
    """Parse and validate a TrackingDestination into a LinearConfig."""
    try:
        validate_linear_destination(route)
    except (TypeError, ValueError) as exc:
        raise ConfigurationError(str(exc)) from None
    options = route.options or {}
    raw_state_map = options.get("state_map") or {}
    state_map = MappingProxyType({key: value.strip() for key, value in raw_state_map.items()})
    board_url = _validate_https_url(route.board_url, required_host="linear.app") if route.board_url else None
    default_project = options.get("default_project")
    return LinearConfig(
        account=route.account.strip(),  # type: ignore[union-attr]
        team_id=route.target.strip(),  # type: ignore[union-attr]
        api_key_env=options.get("api_key_env", "LINEAR_API_KEY"),
        board_url=board_url,
        state_map=state_map,
        default_project=default_project.strip() if isinstance(default_project, str) else None,
        auto_archive_days=options.get("auto_archive_days", 14),
    )


def parse_metadata(description: str | None) -> dict[str, str]:
    """Extract canonical PM Flow metadata fields from a Linear issue description."""
    if not description:
        return {}
    match = _META_RE.search(description)
    if match is None:
        return {}
    try:
        raw = json.loads(match.group(1))
    except ValueError:
        raise ReadError("Linear issue contains malformed PM Flow metadata JSON") from None
    if not isinstance(raw, dict):
        raise ReadError("Linear issue PM Flow metadata must be a JSON object")
    parsed: dict[str, str] = {}
    for key, value in raw.items():
        if key not in _MANAGED_FIELDS:
            continue
        if not isinstance(value, str):
            raise ReadError(f"Linear issue metadata field {key!r} must be a string")
        if value:
            parsed[key] = value
    return parsed


def render_description(existing_description: str | None, metadata: Mapping[str, str]) -> str:
    """Render a Linear issue description preserving user text above the PM Flow metadata block."""
    text = existing_description or ""
    match = _META_RE.search(text)
    if match is not None:
        user_body = text[: match.start()].rstrip()
    else:
        marker_idx = text.find(_META_START)
        user_body = text[:marker_idx].rstrip() if marker_idx != -1 else text.rstrip()

    clean: dict[str, str] = {}
    for key in _MANAGED_FIELDS:
        value = metadata.get(key)
        if isinstance(value, str) and value:
            clean[key] = value
    if not clean:
        return user_body

    encoded = json.dumps(clean, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    header_parts = ["**PM Flow**"]
    if "task_key" in clean:
        header_parts.append(f"`{clean['task_key']}`")
    if "state" in clean:
        header_parts.append(f"**Estado:** {clean['state']}")
    if "followup_on" in clean:
        header_parts.append(f"**Seguimiento:** {clean['followup_on']}")
    if "pause_review_on" in clean:
        header_parts.append(f"**Revisar pausa:** {clean['pause_review_on']}")
    if "closed_on" in clean:
        header_parts.append(f"**Cierre:** {clean['closed_on']}")

    lines = [
        _META_START,
        encoded,
        "-->",
        "---",
        " · ".join(header_parts),
    ]
    for key, label in _SUMMARY_BULLETS:
        if key in clean:
            lines.append(f"- **{label}:** {clean[key]}")
    block = "\n".join(lines)
    return f"{user_body}\n\n{block}" if user_body else block


def _object(value: object, context: str = "object") -> JsonObject:
    if not isinstance(value, dict):
        raise ReadError(f"Linear returned an incomplete {context}")
    return value


def _connection(value: object) -> tuple[list[JsonObject], str | None]:
    conn = _object(value, "page")
    nodes = conn.get("nodes")
    page_info = _object(conn.get("pageInfo"), "pageInfo")
    has_next = page_info.get("hasNextPage")
    if not isinstance(nodes, list) or type(has_next) is not bool:
        raise ReadError("Linear returned an incomplete paginated connection")
    cursor = page_info.get("endCursor") if has_next else None
    if has_next and not _nonempty_string(cursor):
        raise ReadError("Linear returned an incomplete pagination cursor")
    return [_object(node, "node") for node in nodes], cursor


def _check_cursor(cursor: str, seen: set[str]) -> None:
    if cursor in seen:
        raise ReadError("Linear returned a repeated pagination cursor")
    seen.add(cursor)


def _http_graphql_request(query: str, variables: JsonObject, api_key: str) -> JsonObject:
    payload = json.dumps({"query": query, "variables": variables}).encode("utf-8")
    request = urllib.request.Request(
        LINEAR_API_URL,
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": api_key,
            "User-Agent": "pm-flow/1",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=LINEAR_API_TIMEOUT) as response:
            raw = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise ConfigurationError(f"Linear API authentication failed (HTTP {exc.code})") from None
        raise ReadError(f"Linear API request failed (HTTP {exc.code})") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        detail = redact_secrets(str(exc), extra_secret=api_key)
        raise ReadError(f"Linear API transport error: {detail}") from None
    try:
        decoded = json.loads(raw)
    except ValueError:
        raise ReadError("Linear API returned invalid JSON") from None
    return _object(decoded, "GraphQL envelope")


def _extract_linked_issue(description: str | None) -> str | None:
    if not description:
        return None
    match = _LINKED_ISSUE_RE.search(description)
    return match.group(1) if match else None


def _linked_issue_title(url: str) -> str:
    match = _GITHUB_ISSUE_URL.fullmatch(url)
    if match:
        return f"Linked issue: {match[1]}/{match[2]}#{match[3]}"
    return f"Linked issue: {url}"


def _parse_iso_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _is_auth_error(errors: list[object]) -> bool:
    for entry in errors:
        if not isinstance(entry, dict):
            continue
        extensions = entry.get("extensions")
        if isinstance(extensions, dict) and extensions.get("code") in ("AUTHENTICATION_ERROR", "FORBIDDEN"):
            return True
        message = entry.get("message")
        if isinstance(message, str) and any(
            token in message.lower() for token in ("authentication", "unauthorized", "invalid api key", "forbidden")
        ):
            return True
    return False


def _is_not_found_error(errors: list[object]) -> bool:
    for entry in errors:
        if not isinstance(entry, dict):
            continue
        extensions = entry.get("extensions")
        if isinstance(extensions, dict) and extensions.get("code") == "ENTITY_NOT_FOUND":
            return True
        message = entry.get("message")
        if isinstance(message, str) and "entity not found" in message.lower():
            return True
    return False


class LinearTracker:
    """Linear GraphQL transport implementing PM Flow TrackingTransport plus Linear-native operations."""

    def __init__(
        self,
        config: LinearConfig,
        *,
        requester: Requester | None = None,
    ) -> None:
        if (
            not _nonempty_string(config.account)
            or not _nonempty_string(config.team_id)
            or not isinstance(config.api_key_env, str)
            or not _ENV_VAR_NAME.fullmatch(config.api_key_env)
            or type(config.auto_archive_days) is not int
            or config.auto_archive_days < 1
        ):
            raise ConfigurationError("Invalid Linear tracker configuration")
        if config.board_url is not None:
            try:
                _validate_https_url(config.board_url, required_host="linear.app")
            except ValueError as exc:
                raise ConfigurationError(str(exc)) from None
        for key, value in config.state_map.items():
            if key not in STATES or not _nonempty_string(value):
                raise ConfigurationError(f"Invalid Linear state_map entry: {key!r}")
        self._config = config
        self._requester: Requester = requester or _http_graphql_request
        self._state_ids: dict[str, str] = {}
        self._team_states: dict[str, dict[str, str]] = {}
        self._default_project_id: str | None = None

    def _get_api_key(self) -> str:
        value = os.environ.get(self._config.api_key_env, "").strip()
        if not value:
            raise ConfigurationError("Linear API key environment variable is not set")
        return value

    def _call(self, query: str, variables: JsonObject, *, allow_not_found: bool = False) -> JsonObject:
        api_key = self._get_api_key()
        try:
            result = _object(self._requester(query, variables, api_key), "GraphQL response")
        except ConfigurationError as exc:
            raise ConfigurationError(redact_secrets(str(exc), extra_secret=api_key)) from None
        except ItemUnavailable as exc:
            raise ItemUnavailable(redact_secrets(str(exc), extra_secret=api_key)) from None
        except ReadError as exc:
            raise ReadError(redact_secrets(str(exc), extra_secret=api_key)) from None
        except (OSError, ValueError, RuntimeError, TypeError) as exc:
            detail = redact_secrets(str(exc), extra_secret=api_key)
            raise ReadError(f"Linear GraphQL request failed: {detail}") from None

        errors = result.get("errors")
        if isinstance(errors, list) and errors:
            if _is_auth_error(errors):
                raise ConfigurationError("Linear API authentication failed")
            if allow_not_found and _is_not_found_error(errors):
                raise ItemUnavailable("Linear issue is no longer accessible")
            first = errors[0]
            raw_msg = first.get("message") if isinstance(first, dict) else str(first)
            msg = redact_secrets(str(raw_msg or "GraphQL error"), extra_secret=api_key)
            raise ReadError(f"Linear returned GraphQL errors: {msg}")
        return _object(result.get("data"), "GraphQL data")

    def _resolve_states(self, raw_states: object) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
        nodes = _object(raw_states, "team states").get("nodes")
        if not isinstance(nodes, list):
            raise ConfigurationError("Linear team did not return workflow states")
        states: list[dict[str, str]] = []
        for entry in nodes:
            node = _object(entry, "workflow state")
            sid, name, stype = node.get("id"), node.get("name"), node.get("type")
            if _nonempty_string(sid) and _nonempty_string(name) and _nonempty_string(stype):
                states.append({"id": sid.strip(), "name": name.strip(), "type": stype.strip().casefold()})
        by_exact = {state["name"]: state for state in states}
        by_folded = {state["name"].casefold(): state for state in states}
        by_type: dict[str, list[dict[str, str]]] = {}
        for state in states:
            by_type.setdefault(state["type"], []).append(state)

        resolved: dict[str, str] = {}
        for pm_state in STATES:
            configured = self._config.state_map.get(pm_state)
            if configured is not None:
                found = by_exact.get(configured) or by_folded.get(configured.casefold())
                if found is None:
                    raise ConfigurationError(
                        f"Configured Linear workflow state {configured!r} for {pm_state!r} was not found"
                    )
                resolved[pm_state] = found["id"]
                continue

            matched = None
            for candidate in _COMMON_STATE_NAMES[pm_state]:
                if candidate in by_folded:
                    matched = by_folded[candidate]
                    break
            if matched is None:
                for state_type in _FALLBACK_STATE_TYPES[pm_state]:
                    bucket = by_type.get(state_type)
                    if bucket:
                        matched = bucket[0]
                        break
            if matched is None:
                raise ConfigurationError(f"Linear team is missing a workflow state for {pm_state!r}")
            resolved[pm_state] = matched["id"]

        states_by_id = {state["id"]: state for state in states}
        return resolved, states_by_id

    def _count_active_issues(self) -> int:
        seen_ids: set[str] = set()
        seen_cursors: set[str] = set()
        after: str | None = None
        for _ in range(_MAX_COUNT_PAGES):
            data = self._call(_ACTIVE_ISSUES_COUNT_QUERY, {"after": after})
            nodes, after = _connection(data.get("issues"))
            for node in nodes:
                issue_id = node.get("id")
                if _nonempty_string(issue_id):
                    seen_ids.add(issue_id)
            if after is None:
                break
            _check_cursor(after, seen_cursors)
        return len(seen_ids)

    def _build_fields(self, team_id: str, state_ids: Mapping[str, str]) -> Mapping[str, ProjectField]:
        fields: dict[str, ProjectField] = {}
        for key in _MANAGED_FIELDS:
            data_type = _FIELD_DATA_TYPES[key]
            if key == "state":
                options: Mapping[str, str] = MappingProxyType({
                    STATE_NAMES[pm_key]: state_ids[pm_key] for pm_key in STATES
                })
            elif key == "publication":
                options = MappingProxyType({
                    INCOMPLETE: f"linear:{team_id}:publication:incomplete",
                    CONFIRMED: f"linear:{team_id}:publication:confirmed",
                })
            else:
                options = MappingProxyType({})
            fields[key] = ProjectField(f"linear:{team_id}:{key}", data_type, options)
        return MappingProxyType(fields)

    def verify(self) -> Board:
        """Verify viewer, configured Linear team, workflow states, and active issue count."""
        try:
            data = self._call(_VERIFY_QUERY, {"teamId": self._config.team_id}, allow_not_found=True)
        except ItemUnavailable:
            raise ConfigurationError("Configured Linear team was not found") from None
        viewer = data.get("viewer")
        if not isinstance(viewer, dict) or not _nonempty_string(viewer.get("id")):
            raise ConfigurationError("Linear viewer could not be verified")
        team = data.get("team")
        if not isinstance(team, dict) or team.get("id") != self._config.team_id:
            raise ConfigurationError("Configured Linear team was not found")
        team_key = team.get("key")
        team_name = team.get("name")
        if not _nonempty_string(team_key) or not _nonempty_string(team_name):
            raise ConfigurationError("Linear team metadata is incomplete")
        org = team.get("organization")
        org_url_key = (
            org.get("urlKey").strip()
            if isinstance(org, dict) and _nonempty_string(org.get("urlKey"))
            else self._config.account
        )
        state_ids, team_states = self._resolve_states(team.get("states"))
        self._state_ids = state_ids
        self._team_states = team_states

        active_count = self._count_active_issues()
        board_url = (
            self._config.board_url
            or f"https://linear.app/{org_url_key}/team/{team_key.strip()}/active"
        )
        fields = self._build_fields(self._config.team_id, state_ids)
        metadata: dict[str, object] = {
            "team_key": team_key.strip(),
            "team_name": team_name.strip(),
            "organization_url_key": org_url_key,
            "active_issue_count": active_count,
            "free_tier_limit": FREE_TIER_ISSUE_LIMIT,
            "free_tier_warning": active_count >= FREE_TIER_WARNING_THRESHOLD,
            "free_tier_at_limit": active_count >= FREE_TIER_ISSUE_LIMIT,
        }
        return Board(self._config.team_id, board_url, fields, True, metadata=metadata)

    def _write_board(self) -> Board:
        board = self.verify()
        if not board.can_update:
            raise ConfigurationError("Linear destination cannot be updated")
        return board

    def _pm_state_for_linear_state(self, issue_state: Mapping[str, Any]) -> str | None:
        state_id = issue_state.get("id")
        state_name = issue_state.get("name")
        state_type = issue_state.get("type")

        # 1. Explicit configured state_map match by name
        if isinstance(state_name, str) and state_name.strip():
            folded = state_name.strip().casefold()
            for pm_key in STATES:
                configured = self._config.state_map.get(pm_key)
                if configured and configured.casefold() == folded:
                    return pm_key
            # 2. Common name match
            for pm_key in STATES:
                if folded in _COMMON_STATE_NAMES[pm_key]:
                    return pm_key

        # 3. Reverse match by resolved state ID
        if isinstance(state_id, str) and state_id:
            for pm_key in STATES:
                if self._state_ids.get(pm_key) == state_id:
                    return pm_key

        # 4. Fallback by Linear workflow state type
        if isinstance(state_type, str) and state_type.strip():
            return _TYPE_TO_PM_STATE.get(state_type.strip().casefold())
        return None

    def _item_from_issue(self, issue: JsonObject) -> Item:
        item_id = issue.get("id")
        identifier = issue.get("identifier")
        url = issue.get("url")
        if not _nonempty_string(item_id) or not _nonempty_string(identifier):
            raise ReadError("Linear issue is missing required identity fields")
        description = issue.get("description")
        if description is not None and not isinstance(description, str):
            raise ReadError("Linear issue description must be text")
        linked_url = _extract_linked_issue(description)
        if linked_url is not None:
            content_type = "Issue"
            content_id = linked_url
            item_url: str | None = linked_url
        else:
            content_type = DRAFT_CONTENT_TYPE
            content_id = identifier.strip()
            item_url = url.strip() if _nonempty_string(url) else None
        archived = bool(issue.get("archivedAt"))

        values = parse_metadata(description)

        # Reconcile native Linear workflow state if PM Flow manages state on this issue.
        if "state" in values:
            issue_state = issue.get("state")
            if isinstance(issue_state, dict):
                meta_pm_key = _STATE_KEY_BY_LABEL.get(values["state"])
                expected_state_id = self._state_ids.get(meta_pm_key) if meta_pm_key else None
                observed_state_id = issue_state.get("id")
                if observed_state_id != expected_state_id:
                    observed_pm_key = self._pm_state_for_linear_state(issue_state)
                    if observed_pm_key is not None:
                        observed_label = STATE_NAMES[observed_pm_key]
                        if observed_label != values["state"]:
                            values["state"] = observed_label

        # Reconcile native Linear dueDate against metadata followup_on.
        raw_due = issue.get("dueDate")
        due_date = raw_due.strip()[:10] if isinstance(raw_due, str) and raw_due.strip() else None
        if due_date != values.get("followup_on"):
            if due_date is not None:
                values["followup_on"] = due_date
            elif "followup_on" in values:
                values.pop("followup_on", None)

        return Item(
            id=item_id.strip(),
            content_id=content_id,
            content_type=content_type,
            url=item_url,
            archived=archived,
            values=MappingProxyType(values),
        )

    def _team_issues_page(
        self,
        cursor: str | None = None,
        *,
        include_archived: bool = True,
    ) -> tuple[list[JsonObject], str | None]:
        data = self._call(
            _TEAM_ISSUES_QUERY,
            {"teamId": self._config.team_id, "after": cursor, "includeArchived": include_archived},
        )
        team = data.get("team")
        if not isinstance(team, dict):
            raise ConfigurationError("Configured Linear team was not found")
        return _connection(team.get("issues"))

    def _iter_team_issues(self, *, include_archived: bool = True) -> Iterator[JsonObject]:
        seen_cursors: set[str] = set()
        seen_ids: set[str] = set()
        after: str | None = None
        while True:
            nodes, after = self._team_issues_page(after, include_archived=include_archived)
            for node in nodes:
                issue_id = node.get("id")
                if not _nonempty_string(issue_id) or issue_id in seen_ids:
                    raise ReadError("Linear returned an incomplete or repeated issue")
                seen_ids.add(issue_id)
                yield node
            if after is None:
                return
            _check_cursor(after, seen_cursors)

    def read_page(self, cursor: str | None = None) -> ItemPage:
        """Read one page of Linear team issues with reconstructed PM Flow values."""
        self.verify()
        nodes, next_cursor = self._team_issues_page(cursor, include_archived=True)
        if next_cursor is not None and next_cursor == cursor:
            raise ReadError("Linear repeated a page cursor")
        items: list[Item] = []
        seen: set[str] = set()
        for node in nodes:
            item = self._item_from_issue(node)
            if item.id in seen:
                raise ReadError("Linear repeated an issue in the same page")
            seen.add(item.id)
            items.append(item)
        return ItemPage(tuple(items), next_cursor)

    def _get_raw_issue(self, item_id: str) -> JsonObject:
        data = self._call(_ISSUE_BY_ID_QUERY, {"id": item_id}, allow_not_found=True)
        issue = data.get("issue")
        if issue is None:
            raise ItemUnavailable("Linear issue is no longer accessible")
        raw = _object(issue, "issue")
        team = raw.get("team")
        if isinstance(team, dict) and team.get("id") and team.get("id") != self._config.team_id:
            raise ItemUnavailable("Linear issue does not belong to the configured team")
        return raw

    def get_item(self, item_id: str) -> Item:
        """Fetch a single Linear issue by ID with full reconstructed PM Flow metadata."""
        if not _nonempty_string(item_id):
            raise ConfigurationError("Linear issue ID must be provided")
        self.verify()
        return self._item_from_issue(self._get_raw_issue(item_id))

    def find_draft(self, marker: str) -> tuple[Item, ...]:
        """Find every team issue containing the exact correlation marker on its own line."""
        if not marker or marker.splitlines() != [marker]:
            raise ConfigurationError("Draft correlation marker must be a nonempty single line")
        self.verify()
        matches: list[Item] = []
        for node in self._iter_team_issues(include_archived=True):
            description = node.get("description") or ""
            if not isinstance(description, str):
                raise ReadError("Linear returned an issue without a readable description")
            item = self._item_from_issue(node)
            if item.content_type == DRAFT_CONTENT_TYPE and marker in description.splitlines():
                matches.append(item)
        return tuple(matches)

    def find_issue(self, content_id: str) -> tuple[Item, ...]:
        """Find every team issue linked to the given external issue URL marker."""
        if not _nonempty_string(content_id):
            raise ConfigurationError("Issue content ID must be provided")
        self.verify()
        target = content_id.strip().casefold()
        matches: list[Item] = []
        for node in self._iter_team_issues(include_archived=True):
            item = self._item_from_issue(node)
            if item.content_type == "Issue" and item.content_id.casefold() == target:
                matches.append(item)
        return tuple(matches)

    def resolve_issue(self, url: str) -> str:
        """Validate and normalize an HTTPS issue URL for use as a stable link anchor."""
        try:
            return _validate_https_url(url)
        except ValueError as exc:
            raise ConfigurationError(str(exc)) from None

    def _resolve_default_project_id(self) -> str | None:
        if not self._config.default_project:
            return None
        if self._default_project_id is not None:
            return self._default_project_id
        target = self._config.default_project.strip()
        target_folded = target.casefold()
        for project in self.list_projects():
            if project.id == target or project.name.strip().casefold() == target_folded:
                self._default_project_id = project.id
                return project.id
        return None

    def add_draft(
        self,
        title: str,
        body: str,
        *,
        before_send: Callable[[], None] | None = None,
    ) -> Item:
        """Create a new Linear issue for a PM Flow task draft."""
        if not _nonempty_string(title) or not _nonempty_string(body):
            raise ConfigurationError("Draft creation requires a title and correlation body")
        self._write_board()
        input_data: JsonObject = {
            "teamId": self._config.team_id,
            "title": title,
            "description": body,
        }
        project_id = self._resolve_default_project_id()
        if project_id:
            input_data["projectId"] = project_id
        if before_send is not None:
            before_send()
        try:
            data = self._call(_ISSUE_CREATE_MUTATION, {"input": input_data})
            payload = _object(data.get("issueCreate"), "issueCreate payload")
            if payload.get("success") is not True:
                raise ReadError("Linear issueCreate did not report success")
            item = self._item_from_issue(_object(payload.get("issue"), "created issue"))
        except (ReadError, ConfigurationError, KeyError, TypeError, ValueError) as exc:
            raise MutationUncertain(
                redact_secrets(f"Linear issue creation could not be verified: {exc}")
            ) from None
        if item.content_type != DRAFT_CONTENT_TYPE or item.archived:
            raise MutationUncertain("Linear did not confirm an open issue")
        return item

    def add_issue(
        self,
        content_id: str,
        *,
        expected_url: str,
        before_send: Callable[[], None] | None = None,
    ) -> Item:
        """Create a Linear issue linked to an authorized external issue URL."""
        normalized_anchor = self.resolve_issue(content_id)
        normalized_expected = self.resolve_issue(expected_url)
        if normalized_anchor.casefold() != normalized_expected.casefold():
            raise ConfigurationError("Issue content ID does not match expected URL")
        self._write_board()
        description = f"<!-- pm-flow:linked-issue:{normalized_expected} -->\nLinked issue: {normalized_expected}"
        input_data: JsonObject = {
            "teamId": self._config.team_id,
            "title": _linked_issue_title(normalized_expected),
            "description": description,
        }
        project_id = self._resolve_default_project_id()
        if project_id:
            input_data["projectId"] = project_id
        if before_send is not None:
            before_send()
        try:
            data = self._call(_ISSUE_CREATE_MUTATION, {"input": input_data})
            payload = _object(data.get("issueCreate"), "issueCreate payload")
            if payload.get("success") is not True:
                raise ReadError("Linear issueCreate did not report success")
            item = self._item_from_issue(_object(payload.get("issue"), "created linked issue"))
        except (ReadError, ConfigurationError, KeyError, TypeError, ValueError) as exc:
            raise MutationUncertain(
                redact_secrets(f"Linear linked issue creation could not be verified: {exc}")
            ) from None
        if (
            item.content_type != "Issue"
            or item.content_id.casefold() != normalized_expected.casefold()
            or item.url is None
            or item.url.casefold() != normalized_expected.casefold()
            or item.archived
        ):
            raise MutationUncertain("Linear did not confirm the requested linked issue")
        return item

    @staticmethod
    def _validate_field_value(field_name: str, value: str | None) -> None:
        if value is None:
            return
        if not _nonempty_string(value):
            raise ConfigurationError("Use an explicit clear (None) for an empty managed field value")
        if field_name == "state" and value not in _STATE_KEY_BY_LABEL:
            raise ConfigurationError(f"Unknown PM state label: {value!r}")
        if field_name == "publication" and value not in (INCOMPLETE, CONFIRMED):
            raise ConfigurationError(f"Unknown publication status: {value!r}")
        if field_name in _DATE_FIELDS:
            try:
                if date.fromisoformat(value).isoformat() != value:
                    raise ValueError
            except ValueError:
                raise ConfigurationError("Managed date must have YYYY-MM-DD format") from None

    def set_field(
        self,
        item_id: str,
        field: str,
        value: str | None,
        *,
        expected: Item | None = None,
        before_send: Callable[[], None] | None = None,
    ) -> Item:
        """Update one managed PM Flow field on a Linear issue with optimistic concurrency check."""
        if field not in _MANAGED_FIELDS or not _nonempty_string(item_id):
            raise ConfigurationError("A managed field key and Linear issue ID are required")
        self._validate_field_value(field, value)
        self._write_board()
        raw_issue = self._get_raw_issue(item_id)
        current = self._item_from_issue(raw_issue)
        if expected is not None and current.fingerprint != expected.fingerprint:
            raise ConcurrentEdit(current)
        if current.archived:
            raise ConfigurationError("An archived Linear issue cannot be updated")

        raw_description = raw_issue.get("description") or ""
        updated_meta = dict(current.values)
        update_input: JsonObject = {}

        if value is None:
            updated_meta.pop(field, None)
            if field == "followup_on":
                update_input["dueDate"] = None
        else:
            updated_meta[field] = value
            if field == "state":
                pm_key = _STATE_KEY_BY_LABEL[value]
                update_input["stateId"] = self._state_ids[pm_key]
            elif field == "followup_on":
                update_input["dueDate"] = value

        update_input["description"] = render_description(raw_description, updated_meta)

        if before_send is not None:
            before_send()
        try:
            data = self._call(_ISSUE_UPDATE_MUTATION, {"id": current.id, "input": update_input})
            payload = _object(data.get("issueUpdate"), "issueUpdate payload")
            if payload.get("success") is not True:
                raise ReadError("Linear issueUpdate did not report success")
            confirmed = self._item_from_issue(_object(payload.get("issue"), "updated issue"))
            if (
                confirmed.id != current.id
                or confirmed.content_id != current.content_id
                or confirmed.content_type != current.content_type
                or confirmed.url != current.url
                or confirmed.archived
                or confirmed.values.get(field) != value
            ):
                raise ReadError("Linear did not confirm the requested field value")
        except (ReadError, ConfigurationError, KeyError, TypeError, ValueError) as exc:
            raise MutationUncertain(
                redact_secrets(f"Linear field update could not be verified: {exc}")
            ) from None
        return confirmed

    # --- Linear-native extensions (Projects, Project Updates, Migration, Archiving) ---

    @staticmethod
    def _parse_project(raw: JsonObject) -> LinearProject:
        project_id = raw.get("id")
        name = raw.get("name")
        if not _nonempty_string(project_id) or not _nonempty_string(name):
            raise ReadError("Linear project is missing required fields")
        state = raw.get("state")
        url = raw.get("url")
        description = raw.get("description")
        return LinearProject(
            id=project_id.strip(),
            name=name.strip(),
            state=state.strip() if isinstance(state, str) and state.strip() else "planned",
            url=url.strip() if isinstance(url, str) and url.strip() else None,
            description=description if isinstance(description, str) else "",
        )

    def list_projects(self) -> list[LinearProject]:
        """List all Linear projects associated with the configured team."""
        projects: list[LinearProject] = []
        seen_cursors: set[str] = set()
        seen_ids: set[str] = set()
        after: str | None = None
        while True:
            data = self._call(_TEAM_PROJECTS_QUERY, {"teamId": self._config.team_id, "after": after})
            team = data.get("team")
            if not isinstance(team, dict):
                raise ConfigurationError("Configured Linear team was not found")
            nodes, after = _connection(team.get("projects"))
            for node in nodes:
                project = self._parse_project(node)
                if project.id not in seen_ids:
                    seen_ids.add(project.id)
                    projects.append(project)
            if after is None:
                return projects
            _check_cursor(after, seen_cursors)

    def ensure_project(
        self,
        name: str,
        *,
        description: str = "",
        summary: str = "",
    ) -> LinearProject:
        """Idempotently find or create a Linear project in the configured team by normalized name."""
        if not _nonempty_string(name):
            raise ConfigurationError("Linear project name must be non-empty")
        normalized = name.strip()
        folded = normalized.casefold()
        for existing in self.list_projects():
            if existing.name.strip().casefold() == folded:
                return existing
        input_data: JsonObject = {
            "name": normalized,
            "teamIds": [self._config.team_id],
        }
        if description:
            input_data["description"] = description
        if summary:
            input_data["summary"] = summary
        data = self._call(_PROJECT_CREATE_MUTATION, {"input": input_data})
        payload = _object(data.get("projectCreate"), "projectCreate payload")
        if payload.get("success") is not True:
            raise ReadError("Linear projectCreate did not report success")
        return self._parse_project(_object(payload.get("project"), "created project"))

    def create_project_update(
        self,
        project_id: str,
        body: str,
        *,
        health: str = "onTrack",
    ) -> dict[str, Any]:
        """Post a status update to a Linear project."""
        if not _nonempty_string(project_id):
            raise ConfigurationError("Linear project_id must be non-empty")
        if not _nonempty_string(body):
            raise ConfigurationError("Project update body must be non-empty")
        if health not in _VALID_PROJECT_HEALTH:
            raise ConfigurationError(
                f"Invalid project update health {health!r}; expected one of: onTrack, atRisk, offTrack"
            )
        input_data: JsonObject = {
            "projectId": project_id.strip(),
            "body": body,
            "health": health,
        }
        data = self._call(_PROJECT_UPDATE_CREATE_MUTATION, {"input": input_data})
        payload = _object(data.get("projectUpdateCreate"), "projectUpdateCreate payload")
        if payload.get("success") is not True:
            raise ReadError("Linear projectUpdateCreate did not report success")
        return _object(payload.get("projectUpdate"), "projectUpdate")

    def _resolve_state_id(self, state_name: str) -> str:
        if not self._state_ids:
            self.verify()
        stripped = state_name.strip()
        if stripped in self._state_ids:
            return self._state_ids[stripped]
        if stripped in _STATE_KEY_BY_LABEL:
            return self._state_ids[_STATE_KEY_BY_LABEL[stripped]]
        folded = stripped.casefold()
        for state in self._team_states.values():
            if state["name"].casefold() == folded:
                return state["id"]
        raise ConfigurationError(f"Unknown Linear workflow state: {state_name!r}")

    def create_issue(
        self,
        title: str,
        description: str,
        *,
        project_id: str | None = None,
        state_name: str | None = None,
        due_date: str | None = None,
        priority: int | None = None,
    ) -> dict[str, Any]:
        """Create a Linear issue directly with optional project, workflow state, due date, and priority."""
        if not _nonempty_string(title):
            raise ConfigurationError("Linear issue title must be non-empty")
        input_data: JsonObject = {
            "teamId": self._config.team_id,
            "title": title,
            "description": description,
        }
        if project_id is not None:
            if not _nonempty_string(project_id):
                raise ConfigurationError("Linear project_id must be non-empty")
            input_data["projectId"] = project_id.strip()
        if state_name is not None:
            input_data["stateId"] = self._resolve_state_id(state_name)
        if due_date is not None:
            try:
                if date.fromisoformat(due_date).isoformat() != due_date:
                    raise ValueError
            except ValueError:
                raise ConfigurationError("due_date must have YYYY-MM-DD format") from None
            input_data["dueDate"] = due_date
        if priority is not None:
            if type(priority) is not int or not 0 <= priority <= 4:
                raise ConfigurationError("priority must be an integer between 0 and 4")
            input_data["priority"] = priority
        data = self._call(_ISSUE_CREATE_MUTATION, {"input": input_data})
        payload = _object(data.get("issueCreate"), "issueCreate payload")
        if payload.get("success") is not True:
            raise ReadError("Linear issueCreate did not report success")
        return _object(payload.get("issue"), "created issue")

    def find_by_source_marker(self, marker: str) -> list[dict[str, Any]]:
        """Search all team issues (including archived) containing an exact source marker line."""
        if not marker or marker.splitlines() != [marker]:
            raise ConfigurationError("Source marker must be a nonempty single line")
        matches: list[dict[str, Any]] = []
        for node in self._iter_team_issues(include_archived=True):
            description = node.get("description") or ""
            if isinstance(description, str) and marker in description.splitlines():
                matches.append(node)
        return matches

    def archive_issue(self, issue_id: str) -> bool:
        """Archive a Linear issue by ID so it does not consume free-tier active issue quota."""
        if not _nonempty_string(issue_id):
            raise ConfigurationError("Linear issue ID must be provided")
        data = self._call(_ISSUE_ARCHIVE_MUTATION, {"id": issue_id.strip()})
        payload = _object(data.get("issueArchive"), "issueArchive payload")
        return payload.get("success") is True

    def archive_completed(
        self,
        *,
        older_than_days: int | None = None,
        now: datetime | None = None,
    ) -> list[str]:
        """Archive non-archived completed/canceled team issues older than the threshold."""
        days = self._config.auto_archive_days if older_than_days is None else older_than_days
        if type(days) is not int or days < 0:
            raise ConfigurationError("older_than_days must be a non-negative integer")
        reference = now if now is not None else datetime.now(UTC)
        if reference.tzinfo is None:
            reference = reference.replace(tzinfo=UTC)
        cutoff = reference - timedelta(days=days)

        archived_ids: list[str] = []
        for node in self._iter_team_issues(include_archived=False):
            if node.get("archivedAt"):
                continue
            state = node.get("state")
            state_type = state.get("type").strip().casefold() if isinstance(state, dict) and isinstance(state.get("type"), str) else ""
            if state_type not in ("completed", "canceled"):
                continue
            timestamp = (
                _parse_iso_datetime(node.get("completedAt"))
                or _parse_iso_datetime(node.get("canceledAt"))
                or _parse_iso_datetime(node.get("updatedAt"))
            )
            if timestamp is not None and timestamp <= cutoff:
                issue_id = node["id"]
                if self.archive_issue(issue_id):
                    archived_ids.append(issue_id)
        return archived_ids


def connect_tracking(
    route: TrackingDestination,
    excluded_roots: tuple[Path, ...],
    factory: Callable[[LinearConfig], TrackingTransport] = LinearTracker,
) -> ProviderConnection:
    """Translate trusted policy into a Linear tracking adapter and v1 field encoding."""
    del excluded_roots
    config = parse_linear_config(route)
    return ProviderConnection(
        transport=factory(config),
        capabilities=frozenset({"search", "read", "create", "link", "update"}),
        state_names=STATE_NAMES,
        incomplete=INCOMPLETE,
        confirmed=CONFIRMED,
        identity=config.signature_identity(),
        draft_content_type=DRAFT_CONTENT_TYPE,
    )
