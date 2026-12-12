"""GitHub Projects V2 transport for the personal PM Flow board."""

import json
import os
import re
import subprocess
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from types import MappingProxyType
from typing import Any

from pmflow.task_policy import TrackingDestination
from pmflow.task_provider import (
    Board,
    ConcurrentEdit,
    ConfigurationError,
    Item,
    ItemPage,
    ItemUnavailable,
    MutationUncertain,
    ProjectField,
    ProviderConnection,
    ProviderError,
    ReadError,
    TrackingTransport,
)
from pmflow.task_store import STATES, TaskError

ProjectsError = ProviderError


@dataclass(frozen=True)
class BoardConfig:
    login: str
    owner: str
    number: int
    project_id: str
    pin_cwd: Path
    field_ids: Mapping[str, str] | None = None

    def signature_identity(self) -> tuple[str, str, int, str, str]:
        return self.login.casefold(), self.owner.casefold(), self.number, self.project_id, str(self.pin_cwd)


_FIELDS = {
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
_OPTIONS = {
    "state": (
        "Pendiente",
        "En curso",
        "En revisión",
        "Bloqueada",
        "Pausada",
        "Terminada",
    ),
    "publication": ("Incompleta", "Confirmada"),
}
STATE_NAMES = MappingProxyType(dict(zip(STATES, _OPTIONS["state"], strict=True)))
_LOGIN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}")
_ISSUE = re.compile(
    r"https://github\.com/([a-zA-Z0-9-]+)/([a-zA-Z0-9_.-]+)/issues/([1-9][0-9]*)"
)
_GH_ENV = {
    "HOME",
    "PATH",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS",
    "LANG",
    "LC_ALL",
}

_BOARD = """
    query PMBoard($owner: String!, $number: Int!, $after: String) {
      viewer { login }
      user(login: $owner) {
        projectV2(number: $number) {
          id number public closed url viewerCanUpdate
          owner { ... on User { login } }
          fields(first: 50, after: $after) {
            pageInfo { hasNextPage endCursor }
            nodes {
              ... on ProjectV2FieldCommon { id name dataType isIssueField }
              ... on ProjectV2SingleSelectField { options { id name } }
            }
          }
        }
      }
    }
"""
_ITEM_FRAGMENT = """
    id isArchived type project { id }
    content {
      __typename
      ... on DraftIssue { id }
      ... on Issue { id url }
    }
"""
_ITEMS = """
    query PMItems($project: ID!, $after: String) {
      node(id: $project) {
        ... on ProjectV2 {
          items(first: 50, after: $after, archivedStates: [NOT_ARCHIVED, ARCHIVED]) {
            pageInfo { hasNextPage endCursor }
            nodes {
              id isArchived type project { id }
              content {
                __typename
                ... on DraftIssue { id body }
                ... on Issue { id url }
              }
            }
          }
        }
      }
    }
"""
_ITEM = f"""
    query PMItem($item: ID!, $after: String) {{
      node(id: $item) {{
        ... on ProjectV2Item {{
          {_ITEM_FRAGMENT}
          fieldValues(first: 50, after: $after) {{
            pageInfo {{ hasNextPage endCursor }}
            nodes {{
              __typename
              ... on ProjectV2ItemFieldValueCommon {{
                field {{ ... on ProjectV2FieldCommon {{ id }} }}
              }}
              ... on ProjectV2ItemFieldTextValue {{ text }}
              ... on ProjectV2ItemFieldDateValue {{ date }}
              ... on ProjectV2ItemFieldSingleSelectValue {{ optionId name }}
            }}
          }}
        }}
      }}
    }}
"""
_ISSUE_QUERY = """
    query PMIssue($owner: String!, $repository: String!, $number: Int!) {
      repository(owner: $owner, name: $repository) {
        issue(number: $number) { id url }
      }
    }
"""
_ISSUE_NODE = """
    query PMIssueNode($id: ID!) {
      node(id: $id) { __typename ... on Issue { id url } }
    }
"""
_UNMANAGED_VALUES = {
    "ProjectV2ItemFieldLabelValue",
    "ProjectV2ItemFieldMilestoneValue",
    "ProjectV2ItemFieldPullRequestValue",
    "ProjectV2ItemFieldRepositoryValue",
    "ProjectV2ItemFieldReviewerValue",
    "ProjectV2ItemFieldUserValue",
    "ProjectV2ItemIssueFieldValue",
}

JsonObject = dict[str, Any]
Request = Callable[[str, JsonObject], object]


def _nonempty_string(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _object(value: object) -> JsonObject:
    if not isinstance(value, dict):
        raise ReadError("GitHub Projects returned an incomplete object")
    return value


def _connection(value: object) -> tuple[list[JsonObject], str | None]:
    node = _object(value)
    nodes, page = node.get("nodes"), _object(node.get("pageInfo"))
    if not isinstance(nodes, list) or type(page.get("hasNextPage")) is not bool:
        raise ReadError("GitHub Projects returned an incomplete page")
    cursor = page.get("endCursor") if page["hasNextPage"] else None
    if page["hasNextPage"] and not _nonempty_string(cursor):
        raise ReadError("GitHub Projects returned an incomplete pagination cursor")
    return [_object(entry) for entry in nodes], cursor


def _check_cursor(cursor: str, seen: set[str]) -> None:
    if cursor in seen:
        raise ReadError("GitHub Projects returned a repeated pagination cursor")
    seen.add(cursor)


def _issue_parts(url: str) -> tuple[str, str, int]:
    match = _ISSUE.fullmatch(url)
    if not match or match[2] in {".", ".."} or len(match[3]) > 10:
        raise ConfigurationError("Issue must have a canonical github.com URL")
    number = int(match[3])
    if number > 2**31 - 1:
        raise ConfigurationError("Issue number is outside the GraphQL integer range")
    return match[1].casefold(), match[2].casefold(), number


def _board_url(config: BoardConfig, url: object) -> str:
    # The canonical UI path is known from the pinned personal board, not remote content.
    expected = f"https://github.com/users/{config.owner}/projects/{config.number}"
    if (
        not isinstance(url, str)
        or url.removesuffix("/").casefold() != expected.casefold()
    ):
        raise ConfigurationError("Configured project has no canonical github.com URL")
    return expected


def _gh_request(config: BoardConfig, query: str, variables: JsonObject) -> object:
    env = {key: value for key, value in os.environ.items() if key in _GH_ENV}
    env.update(
        GH_PROMPT_DISABLED="1",
        GH_NO_UPDATE_NOTIFIER="1",
        GH_NO_EXTENSION_UPDATE_NOTIFIER="1",
    )
    result = subprocess.run(
        [
            "gh",
            "autoaccount",
            "exec",
            "--require-pin",
            "--expect-user",
            config.login,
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
        cwd=config.pin_cwd,
        env=env,
        input=json.dumps({"query": query, "variables": variables}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        check=False,
    )
    if result.returncode:
        raise ReadError("GitHub Projects command failed")
    return json.loads(result.stdout)


class GitHubProjects:
    """Verify a pinned board and perform single attempts against GitHub Projects."""

    def __init__(self, config: BoardConfig, request: Request | None = None) -> None:
        if (
            not _LOGIN.fullmatch(config.login)
            or not _LOGIN.fullmatch(config.owner)
            or type(config.number) is not int
            or not 1 <= config.number <= 2**31 - 1
            or not _nonempty_string(config.project_id)
            or not config.pin_cwd.is_absolute()
        ):
            raise ConfigurationError(
                "Invalid GitHub Projects identity or destination configuration"
            )
        expected_fields = config.field_ids
        if expected_fields is not None and (
            set(expected_fields) != set(_FIELDS)
            or not all(_nonempty_string(value) for value in expected_fields.values())
            or len(set(expected_fields.values())) != len(expected_fields)
        ):
            raise ConfigurationError(
                "Field ID pins must name every managed field with a unique ID"
            )
        self._config = config
        self._request = request or (
            lambda query, variables: _gh_request(config, query, variables)
        )
        self._fields = dict(expected_fields) if expected_fields is not None else None
        self._verified_fields: dict[str, ProjectField] | None = None

    def _call(self, query: str, variables: JsonObject) -> JsonObject:
        try:
            result = _object(self._request(query, variables))
        except (ReadError, OSError, ValueError, subprocess.SubprocessError):
            raise ReadError("GitHub Projects request failed") from None
        if "errors" in result and result["errors"] != []:
            raise ReadError("GitHub Projects returned GraphQL errors")
        return _object(result.get("data"))

    def _verify_page(self, data: JsonObject) -> JsonObject:
        config = self._config
        viewer = _object(data.get("viewer")).get("login")
        if not isinstance(viewer, str) or viewer.casefold() != config.login.casefold():
            raise ConfigurationError(
                "GitHub viewer does not match the configured login"
            )
        project = _object(_object(data.get("user")).get("projectV2"))
        owner = _object(project.get("owner")).get("login")
        if (
            not isinstance(owner, str)
            or owner.casefold() != config.owner.casefold()
            or project.get("id") != config.project_id
            or type(project.get("number")) is not int
            or project["number"] != config.number
            or project.get("closed") is not False
            or project.get("public") is not False
            or type(project.get("viewerCanUpdate")) is not bool
        ):
            raise ConfigurationError(
                "GitHub Project does not match the pinned private open board"
            )
        return project

    def verify(self) -> Board:
        """Read the configured personal board and validate the managed field IDs and types."""
        nodes: list[JsonObject] = []
        seen: set[str] = set()
        after: str | None = None
        can_update = True
        while True:
            project = self._verify_page(
                self._call(
                    _BOARD,
                    {
                        "owner": self._config.owner,
                        "number": self._config.number,
                        "after": after,
                    },
                )
            )
            can_update = can_update and project["viewerCanUpdate"]
            url = _board_url(self._config, project.get("url"))
            page, after = _connection(project.get("fields"))
            nodes.extend(page)
            if after is None:
                break
            _check_cursor(after, seen)
        fields = self._map_fields(nodes)
        if self._verified_fields is not None and self._verified_fields != fields:
            raise ConfigurationError("GitHub Project field mapping changed during the operation")
        self._verified_fields = fields
        return Board(project["id"], url, MappingProxyType(fields), can_update)

    def _map_fields(self, nodes: list[JsonObject]) -> dict[str, ProjectField]:
        fields = {}
        for key, (name, data_type) in _FIELDS.items():
            named = [node for node in nodes if node.get("name") == name]
            if (
                len(named) != 1
                or named[0].get("dataType") != data_type
                or named[0].get("isIssueField") is not False
            ):
                raise ConfigurationError(
                    f"Managed field {key} must be a unique Project custom field of its expected type"
                )
            node = named[0]
            identifier = node.get("id")
            if not _nonempty_string(identifier) or (
                self._fields is not None and identifier != self._fields[key]
            ):
                raise ConfigurationError(
                    f"Managed field {key} does not match its pinned ID"
                )
            options = self._map_options(key, node.get("options"))
            fields[key] = ProjectField(identifier, data_type, MappingProxyType(options))
        ids = {key: value.id for key, value in fields.items()}
        if len(set(ids.values())) != len(ids):
            raise ConfigurationError("Managed fields must have unique GitHub IDs")
        self._fields = ids
        return fields

    @staticmethod
    def _map_options(key: str, raw: object) -> dict[str, str]:
        if key not in _OPTIONS:
            return {}
        if not isinstance(raw, list):
            raise ConfigurationError(f"Managed field {key} has no select options")
        result = {}
        for option in raw:
            row = _object(option)
            name, identifier = row.get("name"), row.get("id")
            if (
                not _nonempty_string(name)
                or not _nonempty_string(identifier)
                or name in result
                or identifier in result.values()
            ):
                raise ConfigurationError(
                    f"Managed field {key} has invalid select options"
                )
            result[name] = identifier
        if not set(_OPTIONS[key]).issubset(result):
            raise ConfigurationError(
                f"Managed field {key} is missing a required select option"
            )
        return result

    def _write_board(self) -> Board:
        board = self.verify()
        if not board.can_update:
            raise ConfigurationError(
                "The configured viewer cannot update the GitHub Project"
            )
        return board

    def _read_items(self, board: Board) -> Iterator[JsonObject]:
        seen: set[str] = set()
        seen_items: set[str] = set()
        after: str | None = None
        while True:
            page, after = self._item_page(board, after)
            for row in page:
                item_id = row.get("id")
                if not _nonempty_string(item_id) or item_id in seen_items:
                    raise ReadError(
                        "GitHub Projects returned an incomplete or repeated item"
                    )
                seen_items.add(item_id)
                yield row
            if after is None:
                return
            _check_cursor(after, seen)

    def _item_page(self, board: Board, cursor: str | None) -> tuple[list[JsonObject], str | None]:
        response = self._call(_ITEMS, {"project": board.id, "after": cursor})
        return _connection(_object(response.get("node")).get("items"))

    def read_page(self, cursor: str | None = None) -> ItemPage:
        board = self.verify()
        rows, next_cursor = self._item_page(board, cursor)
        if next_cursor is not None and next_cursor == cursor:
            raise ReadError("GitHub Projects repeated a page cursor")
        items = []
        seen = set()
        for row in rows:
            if row.get("type") == "PULL_REQUEST" and _object(row.get("content")).get("__typename") == "PullRequest":
                continue
            item = self._parse_item(row, board)
            if item.id in seen:
                raise ReadError("GitHub Projects repeated a project item")
            seen.add(item.id)
            current = self._get_item(item.id, board)
            if (current.content_id, current.content_type) != (item.content_id, item.content_type):
                raise ReadError("GitHub Projects item identity changed while reading its page")
            items.append(current)
        return ItemPage(tuple(items), next_cursor)

    def find_draft(self, marker: str) -> tuple[Item, ...]:
        """Find a complete set of drafts with an exact marker on its own line."""
        if not marker or marker.splitlines() != [marker]:
            raise ConfigurationError(
                "Draft correlation marker must be a nonempty single line"
            )
        return self._find("DraftIssue", marker)

    def find_issue(self, content_id: str) -> tuple[Item, ...]:
        """Find a complete set of linked issues by content ID, including archived items."""
        if not _nonempty_string(content_id):
            raise ConfigurationError("Issue content ID must be provided")
        return self._find("Issue", content_id)

    def _find(self, content_type: str, value: str) -> tuple[Item, ...]:
        board = self.verify()
        matches = []
        for row in self._read_items(board):
            content = _object(row.get("content"))
            if (
                content.get("__typename") == "PullRequest"
                and row.get("type") == "PULL_REQUEST"
            ):
                continue
            item = self._parse_item(row, board)
            if item.content_type != content_type:
                continue
            if content_type == "DraftIssue":
                body = content.get("body")
                if not isinstance(body, str):
                    raise ReadError(
                        "GitHub Projects returned a draft without a readable body"
                    )
                if value in body.splitlines():
                    matches.append(item)
            elif item.content_id == value:
                matches.append(item)
        return tuple(matches)

    @staticmethod
    def _parse_item(row: JsonObject, board: Board) -> Item:
        content = _object(row.get("content"))
        item_id, content_id = row.get("id"), content.get("id")
        content_type = content.get("__typename")
        archived = row.get("isArchived")
        expected = {"DraftIssue": "DRAFT_ISSUE", "Issue": "ISSUE"}
        if (
            not _nonempty_string(item_id)
            or not _nonempty_string(content_id)
            or item_id == content_id
            or type(archived) is not bool
            or not isinstance(content_type, str)
            or content_type not in expected
            or row.get("type") != expected[content_type]
            or _object(row.get("project")).get("id") != board.id
        ):
            raise ReadError("GitHub Projects item identity could not be verified")
        url = content.get("url") if content_type == "Issue" else None
        if content_type == "Issue":
            try:
                if not isinstance(url, str):
                    raise ConfigurationError("Issue URL missing")
                _issue_parts(url)
            except ConfigurationError:
                raise ReadError(
                    "GitHub Projects returned an invalid issue URL"
                ) from None
        return Item(item_id, content_id, content_type, url, archived)

    def resolve_issue(self, url: str) -> str:
        """Resolve a canonical, caller-authorized issue URL to a content ID."""
        owner, repository, number = _issue_parts(url)
        self.verify()
        result = self._call(
            _ISSUE_QUERY, {"owner": owner, "repository": repository, "number": number}
        )
        issue = _object(_object(result.get("repository")).get("issue"))
        canonical_url = issue.get("url")
        try:
            if not isinstance(canonical_url, str) or _issue_parts(canonical_url) != (
                owner,
                repository,
                number,
            ):
                raise ConfigurationError(
                    "GitHub returned a different issue than the requested URL"
                )
        except ConfigurationError:
            raise ReadError(
                "GitHub returned a different issue than the requested URL"
            ) from None
        if not _nonempty_string(issue.get("id")):
            raise ReadError("GitHub returned an issue without a content ID")
        return issue["id"]

    def _mutate(
        self, name: str, input_data: JsonObject, board: Board, *, result_key: str,
        before_send: Callable[[], None] | None = None,
    ) -> Item:
        input_type = name[0].upper() + name[1:] + "Input"
        query = f"""
          mutation PMWrite($input: {input_type}!) {{
            {name}(input: $input) {{ {result_key} {{ {_ITEM_FRAGMENT} }} }}
          }}
        """
        if before_send is not None:
            before_send()
        try:
            data = self._call(query, {"input": input_data})
            return self._parse_item(
                _object(_object(data.get(name)).get(result_key)), board
            )
        except ReadError:
            raise MutationUncertain(
                "GitHub Projects mutation outcome could not be verified"
            ) from None

    def add_draft(self, title: str, body: str, *, before_send: Callable[[], None] | None = None) -> Item:
        """Dispatch one draft creation. The caller persists its marker before calling."""
        if not _nonempty_string(title) or not _nonempty_string(body):
            raise ConfigurationError(
                "Draft creation requires a title and correlation body"
            )
        board = self._write_board()
        item = self._mutate(
            "addProjectV2DraftIssue",
            {
                "projectId": board.id,
                "title": title,
                "body": body,
            },
            board,
            result_key="projectItem",
            before_send=before_send,
        )
        if item.content_type != "DraftIssue" or item.archived:
            raise MutationUncertain(
                "GitHub Projects did not confirm an open draft item"
            )
        return item

    def add_issue(
        self, content_id: str, *, expected_url: str, before_send: Callable[[], None] | None = None,
    ) -> Item:
        """Dispatch one attempt to link an existing issue by its content ID."""
        if not _nonempty_string(content_id):
            raise ConfigurationError("Issue content ID must be provided")
        expected = _issue_parts(expected_url)
        board = self._write_board()
        issue = _object(self._call(_ISSUE_NODE, {"id": content_id}).get("node"))
        if issue.get("__typename") != "Issue" or issue.get("id") != content_id:
            raise ConfigurationError(
                "Configured issue content ID did not resolve to an issue"
            )
        url = issue.get("url")
        if not isinstance(url, str):
            raise ReadError("GitHub returned an issue without a canonical URL")
        if _issue_parts(url) != expected:
            raise ConfigurationError("Issue URL no longer matches the authorized repository and issue")
        item = self._mutate(
            "addProjectV2ItemById",
            {
                "projectId": board.id,
                "contentId": content_id,
            },
            board,
            result_key="item",
            before_send=before_send,
        )
        if (
            item.content_type != "Issue"
            or item.content_id != content_id
            or item.archived
            or item.url is None
            or _issue_parts(item.url) != expected
        ):
            raise MutationUncertain(
                "GitHub Projects did not confirm the requested issue link"
            )
        return item

    @staticmethod
    def _read_value(raw: JsonObject, field: ProjectField) -> str | None:
        value_type, key = {
            "TEXT": ("ProjectV2ItemFieldTextValue", "text"),
            "DATE": ("ProjectV2ItemFieldDateValue", "date"),
            "SINGLE_SELECT": ("ProjectV2ItemFieldSingleSelectValue", "name"),
        }[field.data_type]
        if raw.get("__typename") != value_type or key not in raw:
            raise ReadError(
                "GitHub Projects returned an unsupported managed field value"
            )
        value = raw[key]
        if value is None and (
            field.data_type != "SINGLE_SELECT" or raw.get("optionId") is None
        ):
            return None
        if not isinstance(value, str) or (
            field.data_type == "SINGLE_SELECT"
            and field.options.get(value) != raw.get("optionId")
        ):
            raise ReadError("GitHub Projects returned a malformed managed field value")
        return value

    def _get_item(self, item_id: str, board: Board) -> Item:
        fields_by_id = {
            definition.id: (key, definition) for key, definition in board.fields.items()
        }
        after: str | None = None
        cursors: set[str] = set()
        processed: set[str] = set()
        values: dict[str, str] = {}
        identity = None
        while True:
            result = self._call(_ITEM, {"item": item_id, "after": after})
            if "node" in result and result["node"] is None:
                raise ItemUnavailable("GitHub Project item is no longer accessible")
            row = _object(result.get("node"))
            item = self._parse_item(row, board)
            if item.id != item_id or (identity is not None and item != identity):
                raise ReadError("GitHub Projects item changed identity during read")
            identity = item
            nodes, after = _connection(row.get("fieldValues"))
            for raw in nodes:
                value_type = raw.get("__typename")
                if isinstance(value_type, str) and value_type in _UNMANAGED_VALUES:
                    continue
                field_id = _object(raw.get("field")).get("id")
                if not _nonempty_string(field_id):
                    raise ReadError(
                        "GitHub Projects returned a field value without a field ID"
                    )
                managed = fields_by_id.get(field_id)
                if managed is None:
                    continue
                key, field = managed
                if key in processed:
                    raise ReadError("GitHub Projects repeated a managed field value")
                processed.add(key)
                value = self._read_value(raw, field)
                if value is not None:
                    values[key] = value
            if after is None:
                return Item(
                    item.id,
                    item.content_id,
                    item.content_type,
                    item.url,
                    item.archived,
                    MappingProxyType(values),
                )
            _check_cursor(after, cursors)

    def get_item(self, item_id: str) -> Item:
        """Read board-owned item identity and its complete set of managed values."""
        if not _nonempty_string(item_id):
            raise ConfigurationError("Project item ID must be provided")
        return self._get_item(item_id, self.verify())

    @staticmethod
    def _set_value(field: ProjectField, value: str) -> JsonObject:
        if not _nonempty_string(value):
            raise ConfigurationError(
                "Use an explicit clear for an empty managed field value"
            )
        if field.data_type == "TEXT":
            return {"text": value}
        if field.data_type == "SINGLE_SELECT":
            if value not in field.options:
                raise ConfigurationError("Unknown managed field option")
            return {"singleSelectOptionId": field.options[value]}
        try:
            if date.fromisoformat(value).isoformat() != value:
                raise ValueError
        except ValueError:
            raise ConfigurationError(
                "Managed date must have YYYY-MM-DD format"
            ) from None
        return {"date": value}

    def set_field(
        self, item_id: str, field: str, value: str | None, *, expected: Item | None = None,
        before_send: Callable[[], None] | None = None,
    ) -> Item:
        """Set or clear one managed field and return a verified, complete read-back."""
        if field not in _FIELDS or not _nonempty_string(item_id):
            raise ConfigurationError(
                "A managed field key and project item ID are required"
            )
        board = self._write_board()
        current = self._get_item(item_id, board)
        if expected is not None and current.fingerprint != expected.fingerprint:
            raise ConcurrentEdit(current)
        if current.archived:
            raise ConfigurationError(
                "An archived GitHub Project item cannot be updated"
            )
        spec = board.fields[field]
        input_data = {"projectId": board.id, "itemId": current.id, "fieldId": spec.id}
        operation = "clearProjectV2ItemFieldValue"
        if value is not None:
            input_data["value"] = self._set_value(spec, value)
            operation = "updateProjectV2ItemFieldValue"
        mutated = self._mutate(
            operation, input_data, board, result_key="projectV2Item", before_send=before_send,
        )
        try:
            if (
                mutated.id,
                mutated.content_id,
                mutated.content_type,
                mutated.url,
                mutated.archived,
            ) != (current.id, current.content_id, current.content_type, current.url, False):
                raise ReadError("GitHub Projects returned a different item after write")
            confirmed = self._get_item(item_id, board)
            if (
                confirmed.content_id != current.content_id
                or confirmed.content_type != current.content_type
                or confirmed.url != current.url
                or confirmed.archived
                or confirmed.values.get(field) != value
            ):
                raise ReadError(
                    "GitHub Projects did not confirm the requested field value"
                )
        except ReadError:
            raise MutationUncertain(
                "GitHub Projects field update could not be verified"
            ) from None
        return confirmed


def connect_tracking(
    route: TrackingDestination, excluded_roots: tuple[Path, ...],
    factory: Callable[[BoardConfig], TrackingTransport] = GitHubProjects,
) -> ProviderConnection:
    """Translate trusted policy to a pinned Projects adapter and v1 field encoding."""
    try:
        section = route.options
        if not isinstance(section, dict):
            raise TypeError
        if route.seal is None:
            if set(section) - {"login", "owner", "number", "project_id", "pin_cwd", "field_ids"}:
                raise ValueError
            login, target = section["login"], section["project_id"]
        else:
            if set(section) - {"owner", "number", "pin_cwd", "field_ids"}:
                raise ValueError
            login, target = route.account, route.target
        owner, number = section["owner"], section["number"]
        if (not all(isinstance(value, str) and _LOGIN.fullmatch(value) for value in (login, owner))
                or not _nonempty_string(target) or type(number) is not int or not 1 <= number <= 2**31 - 1):
            raise ValueError
        pin = Path(section["pin_cwd"]).expanduser()
        if not pin.is_absolute():
            raise ValueError
        pin = pin.resolve(strict=True)
        if not pin.is_dir() or any(pin.is_relative_to(root) for root in excluded_roots):
            raise ValueError
        expected_url = f"https://github.com/users/{owner}/projects/{number}"
        if route.board_url and route.board_url.removesuffix("/").casefold() != expected_url.casefold():
            raise ValueError
        fields = section.get("field_ids")
        if fields is not None and (
            not isinstance(fields, dict) or set(fields) != set(_FIELDS)
            or not all(_nonempty_string(value) for value in fields.values())
            or len(set(fields.values())) != len(fields)
        ):
            raise ValueError
        config = BoardConfig(login, owner, number, target, pin, fields)
    except (KeyError, TypeError, ValueError, OSError, RuntimeError):
        raise TaskError("github_config", "Configure the pinned GitHub Project in tasks.toml.") from None
    return ProviderConnection(
        factory(config), frozenset({"search", "read", "create", "link", "update"}),
        STATE_NAMES, *_OPTIONS["publication"], config.signature_identity(),
    )
