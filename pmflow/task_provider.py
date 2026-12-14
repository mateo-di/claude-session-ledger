"""Version 1 contract for task tracking transports registered by the application."""

import hashlib
import importlib.metadata
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Protocol

from pmflow.task_policy import TrackingDestination

CONTRACT_VERSION = 1
PROVIDER_ENTRY_POINT_GROUP = "pmflow.tracking_providers"
CANONICAL_CAPABILITIES = frozenset({
    "read",
    "write",
    "draft",
    "link_issue",
    "projects",
    "project_updates",
    "archive",
    "migrate_source",
    "migrate_target",
})
_PROVIDER_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
FIELDS = (
    "task_key", "next_step", "blocker", "unblock", "pause_reason", "evidence",
    "started_on", "progressed_on", "followup_on", "pause_review_on", "closed_on", "state",
)


class ProviderError(Exception):
    """A classified failure whose details are kept out of the queue."""


class ConfigurationError(ProviderError):
    """The account, destination or requested operation failed preflight."""


class ReadError(ProviderError):
    """A verified result is unavailable. A mutation has not been dispatched."""


class ItemUnavailable(ReadError):
    """The verified destination no longer exposes the requested item."""


class MutationUncertain(ProviderError):
    """A mutation may have reached the destination and requires reconciliation."""


@dataclass(frozen=True)
class ProjectField:
    id: str
    data_type: str
    options: Mapping[str, str]


@dataclass(frozen=True)
class Board:
    id: str
    url: str
    fields: Mapping[str, ProjectField]
    can_update: bool
    metadata: Mapping[str, object] = field(default_factory=dict)


def destination_signature(identity: tuple, board: Board, encoding: tuple = ()) -> str:
    fields = {key: [field.id, field.data_type, dict(field.options)] for key, field in board.fields.items()}
    value = [*identity, board.id, board.url, fields, *encoding]
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class Item:
    id: str
    content_id: str
    # These values are also persisted by v1 task delivery records.
    content_type: str  # DraftIssue or Issue
    url: str | None
    archived: bool
    values: Mapping[str, str] = field(default_factory=dict)

    @property
    def fingerprint(self) -> str:
        snapshot = (self.id, self.content_id, self.content_type, self.url, self.archived, dict(self.values))
        return hashlib.sha256(json.dumps(snapshot, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class ItemPage:
    items: tuple[Item, ...]
    next_cursor: str | None


class ConcurrentEdit(ProviderError):
    def __init__(self, item: Item) -> None:
        super().__init__("Tracking item changed before mutation")
        self.item = item


class TrackingTransport(Protocol):
    """Verify the configured identity on use and return complete read-back values.

    Searches return every exact match or raise ReadError. Mutations call before_send
    after preflight and immediately before dispatch. Once dispatched, any missing or
    unverified result raises MutationUncertain, even if the response looks retryable.
    Updates compare the complete expected item, including its managed values.
    """

    def verify(self) -> Board: ...
    def read_page(self, cursor: str | None = None) -> ItemPage: ...
    def get_item(self, item_id: str) -> Item: ...
    def find_draft(self, marker: str) -> tuple[Item, ...]: ...
    def find_issue(self, content_id: str) -> tuple[Item, ...]: ...
    def resolve_issue(self, url: str) -> str: ...
    def add_draft(self, title: str, body: str, *, before_send: Callable[[], None]) -> Item: ...
    def add_issue(self, content_id: str, *, expected_url: str, before_send: Callable[[], None]) -> Item: ...
    def set_field(self, item_id: str, field: str, value: str | None, *, expected: Item,
                  before_send: Callable[[], None]) -> Item: ...


@dataclass(frozen=True)
class ProviderConnection:
    transport: TrackingTransport
    capabilities: frozenset[str]
    state_names: Mapping[str, str]
    incomplete: str
    confirmed: str
    identity: tuple
    draft_content_type: str = "DraftIssue"

    def project(self, payload: dict) -> dict[str, str]:
        values = {name: payload[name] for name in FIELDS if payload.get(name)}
        values["state"] = self.state_names[payload["state"]]
        values["publication"] = self.confirmed
        return values


@dataclass(frozen=True)
class ProviderPlugin:
    version: int
    # Construction interprets trusted settings locally. Transport methods do I/O.
    connect: Callable[[TrackingDestination, tuple[Path, ...]], ProviderConnection]
    name: str = ""
    description: str = ""
    capabilities: frozenset[str] = frozenset()
    error_prefix: str = "provider"
    validate_destination: Callable[[TrackingDestination], None] | None = None


_ENTRY_POINT_ERRORS = (
    ImportError,
    AttributeError,
    OSError,
    RuntimeError,
    SyntaxError,
    TypeError,
    ValueError,
    LookupError,
    ProviderError,
)


class ProviderRegistry:
    """Extensible registry of built-in, programmatic, and entry-point tracking providers."""

    def __init__(self) -> None:
        self._plugins: dict[str, ProviderPlugin] = {}
        self._sources: dict[str, str] = {}

    def register(
        self,
        name: str,
        plugin: ProviderPlugin,
        *,
        replace: bool = False,
        source: str = "builtin",
    ) -> None:
        if not isinstance(name, str) or not _PROVIDER_NAME.fullmatch(name):
            raise ValueError(f"Invalid provider name: {name!r}")
        if not isinstance(plugin, ProviderPlugin):
            raise TypeError("Provider must be a ProviderPlugin instance")
        if type(plugin.version) is not int or plugin.version < 1:
            raise ValueError("Provider plugin version must be a positive integer")
        if not callable(plugin.connect):
            raise TypeError("Provider plugin connect must be callable")
        if plugin.validate_destination is not None and not callable(plugin.validate_destination):
            raise TypeError("Provider plugin validate_destination must be callable or None")
        if not replace and name in self._plugins:
            raise ValueError(f"Provider {name!r} is already registered")
        self._plugins[name] = plugin
        self._sources[name] = source

    def get(self, name: str) -> ProviderPlugin | None:
        return self._plugins.get(name)

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._plugins))

    def as_dict(self) -> dict[str, ProviderPlugin]:
        return dict(self._plugins)

    def load_entry_points(
        self,
        group: str = PROVIDER_ENTRY_POINT_GROUP,
        *,
        entry_points_fn: Callable[..., Any] | None = None,
    ) -> list[dict[str, str]]:
        warnings: list[dict[str, str]] = []
        loader = importlib.metadata.entry_points if entry_points_fn is None else entry_points_fn
        try:
            entries = loader(group=group)
        except _ENTRY_POINT_ERRORS as exc:
            warnings.append({"entry_point": group, "error": str(exc) or type(exc).__name__})
            return warnings
        for entry in entries:
            ep_name = getattr(entry, "name", "")
            label = str(ep_name) if ep_name else repr(entry)
            if isinstance(ep_name, str) and ep_name in self._plugins:
                warnings.append({
                    "entry_point": label,
                    "error": f"Provider {ep_name!r} is already registered",
                })
                continue
            try:
                loaded = entry.load()
                if not isinstance(loaded, ProviderPlugin) and callable(loaded):
                    loaded = loaded()
                if not isinstance(loaded, ProviderPlugin):
                    raise TypeError("Entry point did not resolve to a ProviderPlugin")
                target_name = ep_name if isinstance(ep_name, str) and ep_name else loaded.name
                self.register(target_name, loaded, replace=False, source="entry_point")
            except _ENTRY_POINT_ERRORS as exc:
                warnings.append({"entry_point": label, "error": str(exc) or type(exc).__name__})
        return warnings

    def describe(self) -> list[dict[str, object]]:
        return [
            {
                "name": name,
                "version": plugin.version,
                "description": plugin.description,
                "capabilities": sorted(plugin.capabilities),
                "error_prefix": plugin.error_prefix or "provider",
                "source": self._sources.get(name, "builtin"),
            }
            for name, plugin in sorted(self._plugins.items())
        ]


def _connect_github(
    route: TrackingDestination,
    excluded_roots: tuple[Path, ...],
    *,
    github_factory: Callable | None = None,
) -> ProviderConnection:
    from pmflow.github_projects import connect_tracking

    if github_factory is None:
        return connect_tracking(route, excluded_roots)
    return connect_tracking(route, excluded_roots, factory=github_factory)


def _connect_linear(
    route: TrackingDestination,
    excluded_roots: tuple[Path, ...],
    *,
    linear_factory: Callable | None = None,
) -> ProviderConnection:
    from pmflow.linear_provider import connect_tracking

    if linear_factory is None:
        return connect_tracking(route, excluded_roots)
    return connect_tracking(route, excluded_roots, factory=linear_factory)


def _validate_linear_destination(route: TrackingDestination) -> None:
    from pmflow.linear_provider import validate_linear_destination

    validate_linear_destination(route)


def default_registry(
    github_factory: Callable | None = None,
    *,
    linear_factory: Callable | None = None,
    include_entry_points: bool = True,
    entry_points_fn: Callable[..., Any] | None = None,
) -> tuple[ProviderRegistry, list[dict[str, str]]]:
    registry = ProviderRegistry()
    connect = _connect_github if github_factory is None else partial(_connect_github, github_factory=github_factory)
    registry.register(
        "github-projects",
        ProviderPlugin(
            version=CONTRACT_VERSION,
            connect=connect,
            name="github-projects",
            description="GitHub Projects v2 board tracking via gh CLI GraphQL",
            capabilities=frozenset({"read", "write", "draft", "link_issue", "migrate_source"}),
            error_prefix="github",
        ),
        source="builtin",
    )
    linear_connect = (
        _connect_linear if linear_factory is None
        else partial(_connect_linear, linear_factory=linear_factory)
    )
    registry.register(
        "linear",
        ProviderPlugin(
            version=CONTRACT_VERSION,
            connect=linear_connect,
            name="linear",
            description="Linear team & project board tracking via GraphQL API",
            capabilities=frozenset({
                "read",
                "write",
                "draft",
                "link_issue",
                "projects",
                "project_updates",
                "archive",
                "migrate_target",
            }),
            error_prefix="linear",
            validate_destination=_validate_linear_destination,
        ),
        source="builtin",
    )
    warnings: list[dict[str, str]] = []
    if include_entry_points:
        warnings = registry.load_entry_points(entry_points_fn=entry_points_fn)
    return registry, warnings


def registered_providers(
    github_factory: Callable | None = None,
    *,
    linear_factory: Callable | None = None,
) -> dict[str, ProviderPlugin]:
    registry, _ = default_registry(github_factory=github_factory, linear_factory=linear_factory)
    return registry.as_dict()
