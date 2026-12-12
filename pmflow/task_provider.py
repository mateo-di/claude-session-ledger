"""Version 1 contract for task tracking transports registered by the application."""

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Protocol

from pmflow.task_policy import TrackingDestination

CONTRACT_VERSION = 1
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


def registered_providers(github_factory: Callable | None = None) -> dict[str, ProviderPlugin]:
    from pmflow.github_projects import connect_tracking

    connect = connect_tracking if github_factory is None else partial(connect_tracking, factory=github_factory)
    return {"github-projects": ProviderPlugin(CONTRACT_VERSION, connect)}
