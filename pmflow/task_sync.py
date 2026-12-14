"""Durable projection of the task outbox to its authorized tracking destinations."""

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Mapping
from datetime import date
from uuid import UUID, uuid4

from pmflow.github_projects import STATE_NAMES, BoardConfig
from pmflow.task_policy import TaskPolicy, TrackingDestination
from pmflow.task_provider import (
    CONTRACT_VERSION,
    Board,
    ConcurrentEdit,
    ConfigurationError,
    Item,
    ItemUnavailable,
    MutationUncertain,
    ProviderConnection,
    ProviderPlugin,
    ReadError,
    destination_signature,
    registered_providers,
)
from pmflow.task_provider import (
    FIELDS as _FIELDS,
)
from pmflow.task_store import STATES, TaskError, TaskStore

_DATES = ("started_on", "progressed_on", "followup_on", "pause_review_on", "closed_on")
_CREATE = ("create_draft", "link_issue")
_AUDIT_PAGE_SIZE = 20
_TASK_ORIGIN = "(SELECT context_id FROM task_outbox WHERE task_id=t.id AND revision=1) AS capture_context"
_STATE_NAMES = STATE_NAMES  # Used by the GitHub portfolio reader.

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS task_deliveries (
        task_id TEXT PRIMARY KEY REFERENCES tasks(id), destination TEXT NOT NULL,
        board_signature TEXT, item_id TEXT, content_id TEXT, content_type TEXT,
        verified TEXT NOT NULL DEFAULT '{}', confirmed TEXT, observed TEXT,
        attempt_id TEXT REFERENCES task_delivery_attempts(id),
        generation INTEGER NOT NULL DEFAULT 0, detail TEXT, conflict TEXT,
        UNIQUE(destination, item_id), UNIQUE(destination, content_id)
    )""",
    """CREATE TABLE IF NOT EXISTS task_delivery_attempts (
        id TEXT PRIMARY KEY, operation_id TEXT NOT NULL REFERENCES task_outbox(id),
        task_id TEXT NOT NULL REFERENCES tasks(id), revision INTEGER NOT NULL,
        generation INTEGER NOT NULL, step TEXT NOT NULL, anchor TEXT,
        base TEXT NOT NULL, expected TEXT NOT NULL, observed TEXT, response_item_id TEXT, late_response TEXT,
        result TEXT NOT NULL DEFAULT 'in_flight', UNIQUE(task_id, generation)
    )""",
)


class _Superseded(Exception):
    """A durable intent did not dispatch because its local revision changed."""


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _signature(config: BoardConfig, board: Board) -> str:
    return destination_signature(config.signature_identity(), board)


def _provider_signature(route: TrackingDestination, connection: ProviderConnection, board: Board) -> str:
    encoding = ()
    if route.seal is not None:
        encoding = (route.seal, dict(connection.state_names), connection.incomplete, connection.confirmed)
    return destination_signature(connection.identity, board, encoding)


def _route_code(
    route: TrackingDestination,
    code: str,
    providers: Mapping[str, ProviderPlugin] | None = None,
) -> str:
    plugin = providers.get(route.provider) if providers else None
    prefix = plugin.error_prefix if plugin and plugin.error_prefix else "provider"
    return f"{prefix}_{code}"


def _pinned_route(policy: TaskPolicy, operation: sqlite3.Row) -> TrackingDestination:
    route = policy.tracking_destination(operation["destination"])
    origin = operation["capture_context"] or ""
    marker = re.search(r":route:([0-9a-f]{64})\Z", origin)
    if route.seal != (marker[1] if marker else None):
        raise TaskError("queued_context_revoked", "The task's original tracking route changed.")
    return route


def _authorize(operation: sqlite3.Row) -> tuple[TaskPolicy, dict, TrackingDestination]:
    policy = TaskPolicy.load()
    context = policy.authorize_queued_task(dict(operation))
    route = _pinned_route(policy, operation)
    try:
        payload = json.loads(operation["payload"])
        if not isinstance(payload, dict):
            raise TypeError
        key = payload["task_key"]
        if (
            (payload["id"], payload["revision"], payload["destination"])
            != (operation["task_id"], operation["revision"], operation["destination"])
            or type(payload["revision"]) is not int
            or str(UUID(payload["id"])) != payload["id"]
            or key != operation["task_key"]
            or not re.fullmatch(r"PM-[1-9][0-9]*", key)
            or payload["state"] not in STATES
            or not payload["title"]
            or (payload["state"] != "done" and not payload["next_step"])
            or (payload["state"] == "blocked" and not (payload["blocker"] and payload["unblock"]))
            or (payload["state"] == "paused" and not payload["pause_reason"])
            or (payload["state"] in ("in_review", "done") and not payload["evidence"])
        ):
            raise ValueError
        if any(
            payload[field] is not None and date.fromisoformat(payload[field]).isoformat() != payload[field]
            for field in _DATES
        ):
            raise ValueError
        if payload["issue_url"] is not None:
            payload["issue_url"] = policy.issue_url(payload["issue_url"], context)
        policy.validate_snapshot(payload)
    except (KeyError, TypeError, ValueError):
        raise TaskError("invalid_payload", "Queued task has an invalid projection.") from None
    return policy, payload, route


def _historical_route(op: sqlite3.Row) -> tuple[TaskPolicy, TrackingDestination]:
    """Allow comparison of an old confirmation only when its physical origin still matches."""
    policy = TaskPolicy.load()
    previous = op["policy_fingerprint"]
    route = _pinned_route(policy, op)
    if (not previous or previous == policy.fingerprint_for(route) or not op["origin_cwd"]
            or not re.fullmatch(r"[0-9a-f]{64}", previous)):
        raise TaskError("queued_context_revoked", "Missing or invalid historical policy.")
    current = policy.context(op["origin_cwd"], category=op["origin_category"], project=op["project"])
    if (
        (op["profile"], op["destination"], op["scope"]) != (current.profile, current.destination, current.scope)
        or op["origin_cwd"] != current.origin.cwd
        or op["origin_identity"] != current.origin.directory_identity
        or op["context_id"] != previous + ":" + current.context_id.partition(":")[2]
    ):
        raise TaskError("queued_context_revoked", "The physical queued task context changed.")
    return policy, route


def _field_step(current: dict[str, str], desired: dict[str, str], incomplete: str) -> tuple[str, str | None]:
    # Write dependent values and clears before state, and state before publication.
    if current.get("publication") != incomplete:
        return "publication", incomplete
    for key in _FIELDS:
        if current.get(key) != desired.get(key):
            return key, desired.get(key)
    return "publication", desired["publication"]


def _values(item: Item) -> dict[str, str]:
    return {name: value for name, value in item.values.items() if name in (*_FIELDS, "publication")}


def _same_content(
    payload: dict,
    item: Item,
    anchor: str,
    draft_content_type: str = "DraftIssue",
) -> bool:
    url = payload["issue_url"]
    if url is None:
        return item.content_type == draft_content_type
    return (
        item.content_type == "Issue" and item.content_id == anchor
        and item.url is not None and item.url.casefold() == url.casefold()
    )


def _matches(
    delivery: sqlite3.Row,
    item: Item,
    payload: dict,
    draft_content_type: str = "DraftIssue",
) -> bool:
    return (
        not item.archived
        and item.id == delivery["item_id"]
        and item.content_type == delivery["content_type"]
        and item.content_id == delivery["content_id"]
        and _same_content(payload, item, delivery["content_id"], draft_content_type=draft_content_type)
    )


class TaskSync:
    def __init__(
        self, store: TaskStore, provider: Callable | None = None, *,
        providers: Mapping[str, ProviderPlugin] | None = None,
    ) -> None:
        self.store = store
        self.providers = {**registered_providers(provider), **(providers or {})}

    def _route_code(self, route: TrackingDestination, code: str) -> str:
        return _route_code(route, code, self.providers)

    def _connect(self, policy: TaskPolicy, route: TrackingDestination) -> ProviderConnection:
        plugin = self.providers.get(route.provider)
        if plugin is None:
            raise TaskError("unsupported_provider", "The configured tracking provider is unavailable.")
        if plugin.version != route.version or route.version != CONTRACT_VERSION:
            raise TaskError("unsupported_provider_version", "The tracking provider contract version is unsupported.")
        if plugin.validate_destination is not None:
            try:
                plugin.validate_destination(route)
            except (ValueError, TypeError) as exc:
                raise ConfigurationError(str(exc) or "Invalid tracking destination configuration.") from None
        connection = plugin.connect(route, policy.excluded_roots)
        if (set(connection.state_names) != set(STATES)
                or len(set(connection.state_names.values())) != len(STATES)
                or not all(connection.state_names.values())
                or not connection.incomplete or not connection.confirmed
                or connection.incomplete == connection.confirmed
                or not isinstance(connection.draft_content_type, str)
                or not connection.draft_content_type.strip()):
            raise ConfigurationError("The provider's state or publication encoding is invalid.")
        return connection

    @staticmethod
    def _require(connection: ProviderConnection, *capabilities: str) -> None:
        if not set(capabilities).issubset(connection.capabilities):
            raise TaskError("unsupported_provider_operation", "The tracking provider cannot perform this operation.")

    def _verify(self, route: TrackingDestination, connection: ProviderConnection) -> Board:
        self._require(connection, "read")
        board = connection.transport.verify()
        if route.target is not None and board.id != route.target:
            raise ConfigurationError("The verified tracking destination does not match its configured ID.")
        return board

    def _prepare(self) -> None:
        with self.store.transaction(write=True) as db:
            for statement in _SCHEMA:
                db.execute(statement)

    def check(self, destination: str | None = None) -> dict:
        """Verify the trusted remote destination without reading or writing tasks."""
        policy = TaskPolicy.load()
        route = policy.tracking_destination(destination if destination is not None else policy.destination)
        try:
            connection = self._connect(policy, route)
            board = self._verify(route, connection)
        except ConfigurationError:
            raise TaskError(self._route_code(route, "configuration"), "Tracking destination identity or fields did not match.") from None
        except ReadError:
            raise TaskError(self._route_code(route, "read_unavailable"), "Could not verify the tracking destination.") from None
        result = {
            "project_id": board.id, "url": board.url, "can_update": board.can_update,
            "field_ids": {name: field.id for name, field in board.fields.items()},
        }
        if route.seal is not None:
            result.update(provider=route.provider, version=route.version, capabilities=sorted(connection.capabilities))
        if board.metadata:
            result["provider_metadata"] = dict(board.metadata)
        return result

    def status(self, task_id: str, revision: int) -> str:
        # Local status remains readable before any synchronization schema is installed.
        with self.store.transaction() as db:
            row = db.execute(
                "SELECT status FROM task_outbox WHERE task_id=? AND revision=?", (task_id, revision),
            ).fetchone()
            initialized = db.execute(
                "SELECT 1 FROM sqlite_schema WHERE name='task_deliveries'",
            ).fetchone()
            if initialized and row and row["status"] == "pending":
                delivery = db.execute(
                    "SELECT attempt_id,conflict FROM task_deliveries WHERE task_id=?", (task_id,),
                ).fetchone()
                if delivery and delivery["conflict"]:
                    return "conflict"
                if delivery and delivery["attempt_id"]:
                    return "review"
        return row["status"] if row else "unknown"

    def reconcile(self, task_id: str, destination: str, *, keep_local: str | None = None) -> dict:
        """Inspect a frozen projection, or acknowledge exactly what the operator reviewed."""
        self._prepare()
        with self.store.dispatch_lock(destination):
            with self.store.transaction() as db:
                op = db.execute(
                    f"""SELECT o.*,t.task_key,t.project,{_TASK_ORIGIN} FROM task_outbox o
                       JOIN tasks t ON t.id=o.task_id AND t.revision=o.revision
                       WHERE o.task_id=? AND o.destination=?""", (task_id, destination),
                ).fetchone()
                delivery = db.execute("SELECT * FROM task_deliveries WHERE task_id=?", (task_id,)).fetchone()
            if op is None or delivery is None or not delivery["conflict"] or not delivery["item_id"]:
                raise TaskError("no_verified_conflict", "A verified remote item with a recorded conflict is required.")
            if delivery["attempt_id"]:
                raise TaskError("mutation_uncertain", "An unresolved mutation still requires reconciliation by sync.")
            policy, payload, route = _authorize(op)
            try:
                connection = self._connect(policy, route)
                board = self._verify(route, connection)
                if _provider_signature(route, connection, board) != delivery["board_signature"]:
                    raise ConfigurationError
                item = connection.transport.get_item(delivery["item_id"])
            except ConfigurationError:
                raise TaskError(self._route_code(route, "configuration"), "Tracking destination identity or fields did not match.") from None
            except ReadError:
                raise TaskError(self._route_code(route, "read_unavailable"), "Could not verify the conflicting remote item.") from None
            if not _matches(delivery, item, payload, draft_content_type=connection.draft_content_type):
                raise TaskError("remote_identity_changed", "The original project item must be restored first.")
            observed = _values(item)
            token = hashlib.sha256(_json([
                op["id"], op["revision"], delivery["board_signature"], delivery["generation"],
                op["policy_fingerprint"], item.id, item.content_id, observed,
            ]).encode()).hexdigest()
            if keep_local is None:
                return {
                    "task_key": op["task_key"], "status": "conflict", "review_token": token,
                    "confirmed": json.loads(delivery["confirmed"]) if delivery["confirmed"] else None,
                    "observed": observed, "local": connection.project(payload),
                }
            if token != keep_local:
                raise TaskError("stale_conflict_review", "The reviewed projection changed. Inspect the conflict again.")
            _, _, current_route = _authorize(op)
            if current_route != route:
                raise TaskError("queued_context_revoked", "Queued policy changed during conflict review.")
            with self.store.transaction(write=True) as db:
                if not self._current(db, op):
                    raise TaskError("stale_conflict_review", "The local revision changed. Inspect the conflict again.")
                db.execute(
                    "UPDATE task_deliveries SET conflict=NULL,verified=?,observed=? WHERE task_id=?",
                    (_json(observed), _json(observed), task_id),
                )
                self._status(db, op, "pending", None)
            return {"task_key": op["task_key"], "status": "pending"}

    def queue(self, profile: str, destination: str) -> list[dict]:
        self._prepare()
        where = "o.profile=?"
        params = [destination, profile]
        try:
            policy = TaskPolicy.load()
        except TaskError:
            policy = None
        if policy and policy.tracking_destinations:
            where += " AND (o.destination=?"
            params.append(destination)
            if destination == policy.destination:
                others = tuple(policy.tracking_destinations)
                where += f" OR o.destination NOT IN ({','.join('?' for _ in others)})"
                params.extend(others)
            where += ")"
        with self.store.transaction() as db:
            return [dict(row) for row in db.execute(
                f"""SELECT o.id,t.task_key,o.revision,o.destination,
                          CASE WHEN o.status='synced' THEN o.status
                               WHEN o.revision!=t.revision THEN 'superseded'
                               WHEN o.destination!=? THEN 'destination_changed'
                               WHEN o.status='pending' AND d.conflict IS NOT NULL THEN 'conflict'
                               WHEN o.status='pending' AND d.attempt_id IS NOT NULL THEN 'review'
                               ELSE o.status END AS status,
                          CASE WHEN t.revision=o.revision THEN d.detail END AS detail,
                          CASE WHEN t.revision=o.revision THEN d.item_id END AS item_id,
                          a.id AS attempt_id, a.revision AS attempt_revision, a.generation,
                          a.step, a.result AS attempt_result
                   FROM task_outbox o JOIN tasks t ON t.id=o.task_id
                   LEFT JOIN task_deliveries d ON d.task_id=t.id
                   LEFT JOIN task_delivery_attempts a ON a.id=d.attempt_id AND t.revision=o.revision
                   WHERE {where} ORDER BY o.rowid""", params,
            )]

    def sync(self, profile: str, destination: str | None = None, *, automatic: bool = False) -> dict:
        if destination is None:
            policy = TaskPolicy.load()
            destinations = dict.fromkeys((policy.destination, *(policy.tracking_destinations or {})))
            if len(destinations) == 1:
                return self.sync(profile, policy.destination, automatic=automatic)
            results = {}
            for key in destinations:
                try:
                    results[key] = self.sync(profile, key, automatic=automatic)
                except TaskError as error:
                    results[key] = {"error": error.code}
            return {"destinations": results}
        self._prepare()
        with self.store.transaction() as db:
            task_ids = [row[0] for row in db.execute(
                """SELECT o.task_id FROM task_outbox o JOIN tasks t ON t.id=o.task_id AND t.revision=o.revision
                   WHERE o.destination=? AND o.profile=? AND o.status!='synced' ORDER BY o.rowid""",
                (destination, profile),
            )]
        for task_id in task_ids:
            # One pass can project every field. Leave pending work for the next run
            # if local revisions keep arriving while this writer is active.
            for _ in range(2 * (len(_FIELDS) + 4)):
                result = self._step(task_id, profile, destination, automatic)
                if result == "paused":
                    return self._summary(profile, destination)
                if result != "continue":
                    break
        return self._summary(profile, destination)

    def audit(self, profile: str, destination: str, *, after: int = 0) -> dict:
        """Compare a bounded page of published items without dispatching mutations."""
        if not 0 <= after < 2**63 - 1:
            raise TaskError("invalid_audit_cursor", "Use an audit cursor returned by the previous page.")
        self._prepare()
        with self.store.transaction() as db:
            rows = db.execute(
                f"""SELECT o.*,t.task_key,t.project,t.issue_url,o.rowid AS audit_cursor,{_TASK_ORIGIN}
                   FROM task_outbox o
                   JOIN tasks t ON t.id=o.task_id AND t.revision=o.revision
                       AND t.destination=o.destination AND t.profile=o.profile
                   WHERE o.destination=? AND o.profile=? AND o.status='synced' AND o.rowid>?
                   ORDER BY o.rowid LIMIT ?""",
                (destination, profile, after, _AUDIT_PAGE_SIZE + 1),
            ).fetchall()
        page = rows[:_AUDIT_PAGE_SIZE]
        return {
            "audited": [self._audit_item(op) for op in page],
            "next_cursor": page[-1]["audit_cursor"] if len(rows) > len(page) else None,
        }

    def _audit_item(self, op: sqlite3.Row) -> dict:
        result = {"task_key": op["task_key"], "revision": op["revision"]}
        with self.store.dispatch_lock(op["destination"]):
            with self.store.transaction() as db:
                if not self._current(db, op, synchronized=True):
                    return {**result, "status": "superseded"}
                delivery = db.execute(
                    "SELECT * FROM task_deliveries WHERE task_id=?", (op["task_id"],),
                ).fetchone()
            if not delivery or not delivery["item_id"] or not delivery["content_id"] or not delivery["confirmed"]:
                return {**result, "status": "unavailable", "detail": "projection_missing"}
            observed = None
            read_only = False
            try:
                try:
                    policy, payload, route = _authorize(op)
                except TaskError as error:
                    if error.code != "queued_context_revoked":
                        raise
                    policy, route = _historical_route(op)
                    # Use only the confirmed item ID and the local identity for comparison.
                    payload = {"issue_url": op["issue_url"]}
                    read_only = True
                    result.update(read_only=True, warning=error.code)
                connection = self._connect(policy, route)
                if (delivery["destination"] != route.id
                        or _provider_signature(route, connection, self._verify(route, connection))
                        != delivery["board_signature"]):
                    return {**result, "status": "unavailable", "detail": self._route_code(route, "destination_changed")}
                item = connection.transport.get_item(delivery["item_id"])
                if not _matches(delivery, item, payload, draft_content_type=connection.draft_content_type):
                    detail = "remote_archived" if item.archived else "remote_identity_changed"
                else:
                    observed = _values(item)
                    detail = "remote_fields_changed" if observed != json.loads(delivery["confirmed"]) else None
            except TaskError as error:
                return {**result, "status": "unavailable", "detail": error.code}
            except ConfigurationError:
                return {**result, "status": "unavailable", "detail": self._route_code(route, "configuration")}
            except ItemUnavailable:
                detail = "remote_item_unavailable"
            except ReadError:
                return {**result, "status": "unavailable", "detail": self._route_code(route, "read_unavailable")}

            record = detail is not None and not read_only
            if record:
                try:
                    _, _, current_route = _authorize(op)
                except TaskError as error:
                    return {**result, "status": "unavailable", "detail": error.code}
                if current_route != route:
                    return {**result, "status": "unavailable", "detail": self._route_code(route, "destination_changed")}
            with self.store.transaction(write=record) as db:
                if not self._current(db, op, synchronized=True):
                    return {**result, "status": "superseded"}
                if record:
                    self._status(db, op, "conflict", detail)
                    db.execute(
                        "UPDATE task_deliveries SET conflict=?,observed=? WHERE task_id=?",
                        (detail, _json(observed) if observed is not None else None, op["task_id"]),
                    )
            return {**result, "status": "conflict", "detail": detail} if detail else {**result, "status": "verified"}

    def _summary(self, profile: str, destination: str) -> dict:
        return {
            "sync_mode": self._mode(destination),
            "operations": self.queue(profile, destination),
        }

    def _mode(self, destination: str) -> str:
        try:
            policy = TaskPolicy.load()
        except TaskError:
            return self.store.modes(destination)["sync_mode"]
        if destination in (policy.tracking_destinations or {}):
            destination = policy.destination
        return self.store.modes(destination)["sync_mode"]

    def _step(self, task_id: str, profile: str, destination: str, automatic: bool) -> str:
        with self.store.dispatch_lock(destination):
            mode = self._mode(destination)
            if mode not in (("auto",) if automatic else ("manual", "auto")):
                return "paused"
            with self.store.transaction() as db:
                op = db.execute(
                    f"""SELECT o.*, t.task_key,t.project,{_TASK_ORIGIN} FROM task_outbox o
                       JOIN tasks t ON t.id=o.task_id AND t.revision=o.revision
                       WHERE o.task_id=? AND o.profile=? AND o.destination=? AND o.status!='synced'""",
                    (task_id, profile, destination),
                ).fetchone()
                delivery = db.execute("SELECT * FROM task_deliveries WHERE task_id=?", (task_id,)).fetchone()
                attempt = db.execute(
                    "SELECT * FROM task_delivery_attempts WHERE id=?", (delivery["attempt_id"],),
                ).fetchone() if delivery and delivery["attempt_id"] else None
            if op is None:
                return "done"
            try:
                policy, payload, route = _authorize(op)
                if delivery and delivery["conflict"]:
                    return self._record(op, "conflict", delivery["conflict"])
                pinned_signature = delivery["board_signature"] if delivery else None
                if route.seal is None and pinned_signature is None:
                    # Legacy captures only pin the full policy until the board has been verified.
                    captured_policy = (op["capture_context"] or "").partition(":")[0]
                    if captured_policy != op["policy_fingerprint"]:
                        return self._record(op, "blocked", "queued_context_revoked")
                connection = self._connect(policy, route)
                board = self._verify(route, connection)
                if not board.can_update:
                    raise ConfigurationError("Tracking destination cannot be updated")
                signature = _provider_signature(route, connection, board)
                if delivery and (delivery["destination"] != route.id
                                 or pinned_signature not in (None, signature)):
                    return self._record(op, "blocked", self._route_code(route, "destination_changed"))
                if attempt:
                    if attempt["step"] in _CREATE:
                        self._require(connection, "search")
                    return self._recover(
                        op, payload, delivery, attempt, connection.transport,
                        draft_content_type=connection.draft_content_type,
                    )
                self._require(connection, "update")
                if delivery and delivery["item_id"]:
                    return self._project(op, payload, delivery, connection, route)
                self._require(connection, "search", "link" if payload["issue_url"] else "create")
                return self._create(op, payload, connection, route, signature)
            except TaskError as error:
                return self._record(op, "blocked", error.code)
            except ConfigurationError:
                return self._record(op, "blocked", self._route_code(route, "configuration"))
            except ReadError:
                return self._record(op, "review" if attempt else "pending", self._route_code(route, "read_unavailable"))

    @staticmethod
    def _current(db: sqlite3.Connection, op: sqlite3.Row, *, synchronized: bool = False) -> bool:
        return db.execute(
            """SELECT 1 FROM task_outbox o JOIN tasks t ON t.id=o.task_id AND t.revision=o.revision
               WHERE o.id=? AND o.revision=? AND (o.status='synced')=?""",
            (op["id"], op["revision"], synchronized),
        ).fetchone() is not None

    @staticmethod
    def _status(db: sqlite3.Connection, op: sqlite3.Row, status: str, detail: str | None) -> None:
        db.execute(
            "INSERT OR IGNORE INTO task_deliveries(task_id,destination) VALUES (?,?)",
            (op["task_id"], op["destination"]),
        )
        db.execute("UPDATE task_outbox SET status=? WHERE id=?", (status, op["id"]))
        db.execute("UPDATE task_deliveries SET detail=? WHERE task_id=?", (detail, op["task_id"]))

    def _record(
        self, op: sqlite3.Row, status: str, detail: str | None, observed: dict | None = None,
    ) -> str:
        with self.store.transaction(write=True) as db:
            if not self._current(db, op):
                return "continue"
            self._status(db, op, status, detail)
            if status == "conflict" and observed is not None:
                db.execute(
                    "UPDATE task_deliveries SET conflict=?,observed=? WHERE task_id=?",
                    (detail, _json(observed), op["task_id"]),
                )
            elif status == "conflict":
                db.execute("UPDATE task_deliveries SET conflict=? WHERE task_id=?", (detail, op["task_id"]))
        return "done"

    def _intent(
        self, op: sqlite3.Row, signature: str,
        step: str, base: dict, expected: dict, anchor: str | None = None,
    ) -> sqlite3.Row | None:
        with self.store.transaction(write=True) as db:
            if not self._current(db, op):
                return None
            self._status(db, op, "pending", None)
            delivery = db.execute("SELECT * FROM task_deliveries WHERE task_id=?", (op["task_id"],)).fetchone()
            if delivery["attempt_id"] is not None:
                return None
            attempt_id = str(uuid4())
            generation = delivery["generation"] + 1
            db.execute(
                """INSERT INTO task_delivery_attempts
                   (id,operation_id,task_id,revision,generation,step,anchor,base,expected)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (attempt_id, op["id"], op["task_id"], op["revision"], generation, step, anchor,
                 _json(base), _json(expected)),
            )
            db.execute(
                "UPDATE task_deliveries SET attempt_id=?,generation=?,board_signature=? WHERE task_id=?",
                (attempt_id, generation, signature, op["task_id"]),
            )
            return db.execute("SELECT * FROM task_delivery_attempts WHERE id=?", (attempt_id,)).fetchone()

    def _before_send(
        self, op: sqlite3.Row, route: TrackingDestination, connection: ProviderConnection, attempt: sqlite3.Row,
    ) -> Callable[[], None]:
        def recheck() -> None:
            # The adapter can perform more network reads after the intent is persisted.
            # Recheck authorization and the current revision at the end of those reads.
            policy, _, current_route = _authorize(op)
            if current_route != route or self._connect(policy, current_route).identity != connection.identity:
                raise TaskError("queued_context_revoked", "Queued policy changed during synchronization.")
            with self.store.transaction() as db:
                active = db.execute(
                    "SELECT attempt_id,generation FROM task_deliveries WHERE task_id=?", (op["task_id"],),
                ).fetchone()
                if not self._current(db, op) or tuple(active or ()) != (attempt["id"], attempt["generation"]):
                    raise _Superseded

        return recheck

    def _settle(
        self, op: sqlite3.Row, attempt: sqlite3.Row, result: str, *,
        item: Item | None = None, detail: str | None = None, blocked: bool = False,
    ) -> str:
        observed = _values(item) if item is not None else None
        with self.store.transaction(write=True) as db:
            delivery = db.execute("SELECT * FROM task_deliveries WHERE task_id=?", (op["task_id"],)).fetchone()
            if (delivery["attempt_id"], delivery["generation"]) != (attempt["id"], attempt["generation"]):
                return "continue"
            current = self._current(db, op)
            if not current:
                db.execute(
                    "UPDATE task_delivery_attempts SET result=?,late_response=? WHERE id=?",
                    (result if result == "not_sent" else "stale_response",
                     _json({"result": result, "detail": detail, "values": observed, "item_id": item.id if item else None}),
                     attempt["id"]),
                )
                if result == "not_sent":
                    db.execute("UPDATE task_deliveries SET attempt_id=NULL WHERE task_id=?", (op["task_id"],))
                return "continue"
            db.execute(
                "UPDATE task_delivery_attempts SET result=?,observed=?,response_item_id=? WHERE id=? AND generation=?",
                (result, _json(observed) if observed is not None else None,
                 item.id if item else None, attempt["id"], attempt["generation"]),
            )
            if result == "uncertain":
                self._status(db, op, "review", detail)
                return "done"
            if result == "not_sent":
                db.execute("UPDATE task_deliveries SET attempt_id=NULL WHERE task_id=?", (op["task_id"],))
                self._status(db, op, "blocked" if blocked else "pending", detail)
                return "done"
            if result in ("confirmed", "reconciled") and item is not None:
                if not self._identity_available(db, op, item):
                    result, detail = "conflict", "remote_identity_already_linked"
                    db.execute("UPDATE task_delivery_attempts SET result=? WHERE id=?", (result, attempt["id"]))
                else:
                    db.execute(
                        """UPDATE task_deliveries
                           SET attempt_id=NULL,item_id=?,content_id=?,content_type=?,verified=?,observed=?
                           WHERE task_id=?""",
                        (item.id, item.content_id, item.content_type, _json(observed), _json(observed), op["task_id"]),
                    )
                    self._status(db, op, "pending", None)
                    return "continue"
            db.execute(
                "UPDATE task_deliveries SET attempt_id=NULL,conflict=?,observed=? WHERE task_id=?",
                (detail, _json(observed) if observed is not None else None, op["task_id"]),
            )
            self._status(db, op, "conflict", detail)
            return "done"

    @staticmethod
    def _identity_available(db: sqlite3.Connection, op: sqlite3.Row, item: Item) -> bool:
        return db.execute(
            """SELECT 1 FROM task_deliveries WHERE destination=? AND task_id!=?
               AND (item_id=? OR content_id=?)""",
            (op["destination"], op["task_id"], item.id, item.content_id),
        ).fetchone() is None

    def _create(self, op, payload, connection, route, signature) -> str:
        provider = connection.transport
        issue_url = payload["issue_url"]
        step = "link_issue" if issue_url else "create_draft"
        anchor = provider.resolve_issue(issue_url) if issue_url else f"PM Flow task UUID: {payload['id']}"
        found = provider.find_issue(anchor) if issue_url else provider.find_draft(anchor)
        if found:
            if len(found) != 1:
                return self._record(op, "conflict", "multiple_remote_matches")
            item = provider.get_item(found[0].id)
            if item.archived or not _same_content(
                payload, item, anchor, draft_content_type=connection.draft_content_type,
            ) or _values(item):
                return self._record(op, "conflict", "existing_remote_projection", _values(item))
            return self._adopt(op, item, signature)

        attempt = self._intent(op, signature, step, {}, {}, anchor)
        if attempt is None:
            return "continue"
        before_send = self._before_send(op, route, connection, attempt)
        try:
            if issue_url:
                result = provider.add_issue(anchor, expected_url=issue_url, before_send=before_send)
            else:
                result = provider.add_draft(
                    payload["title"], f"{anchor}\nPM Flow key: {payload['task_key']}", before_send=before_send,
                )
        except _Superseded:
            return self._settle(op, attempt, "not_sent", detail="superseded_before_dispatch")
        except TaskError as error:
            return self._settle(op, attempt, "not_sent", detail=error.code, blocked=True)
        except MutationUncertain:
            return self._settle(op, attempt, "uncertain", detail="mutation_uncertain")
        except ConfigurationError:
            return self._settle(op, attempt, "not_sent", detail=self._route_code(route, "configuration"), blocked=True)
        except ReadError:
            return self._settle(op, attempt, "not_sent", detail=self._route_code(route, "write_unavailable"))
        try:
            item = provider.get_item(result.id)
        except (ConfigurationError, ReadError):
            return self._settle(op, attempt, "uncertain", detail="create_readback_unavailable")
        return self._created(
            op, payload, attempt, item, "confirmed",
            draft_content_type=connection.draft_content_type,
        )

    def _adopt(self, op: sqlite3.Row, item: Item, signature: str) -> str:
        with self.store.transaction(write=True) as db:
            if not self._current(db, op):
                return "continue"
            self._status(db, op, "pending", None)
            if not self._identity_available(db, op, item):
                self._status(db, op, "conflict", "remote_identity_already_linked")
                db.execute(
                    "UPDATE task_deliveries SET conflict=? WHERE task_id=?",
                    ("remote_identity_already_linked", op["task_id"]),
                )
                return "done"
            db.execute(
                """UPDATE task_deliveries SET board_signature=?,item_id=?,content_id=?,content_type=?
                   WHERE task_id=?""",
                (signature, item.id, item.content_id, item.content_type, op["task_id"]),
            )
        return "continue"

    def _created(
        self, op, payload, attempt, item: Item, result: str, *,
        draft_content_type: str = "DraftIssue",
    ) -> str:
        if item.archived or not _same_content(
            payload, item, attempt["anchor"], draft_content_type=draft_content_type,
        ) or _values(item):
            return self._settle(op, attempt, "conflict", item=item, detail="existing_remote_projection")
        return self._settle(op, attempt, result, item=item)

    def _recover(
        self, op, payload, delivery, attempt, provider, *,
        draft_content_type: str = "DraftIssue",
    ) -> str:
        if attempt["step"] in _CREATE:
            anchor = attempt["anchor"]
            found = provider.find_issue(anchor) if attempt["step"] == "link_issue" else provider.find_draft(anchor)
            if len(found) != 1:
                detail = "multiple_remote_matches" if found else "creation_match_not_found"
                return self._record(op, "review", detail)
            item = provider.get_item(found[0].id)
            return self._created(op, payload, attempt, item, "reconciled", draft_content_type=draft_content_type)
        item = provider.get_item(delivery["item_id"])
        if not _matches(delivery, item, payload, draft_content_type=draft_content_type):
            return self._settle(op, attempt, "conflict", item=item, detail="remote_identity_changed")
        values = _values(item)
        if values == json.loads(attempt["expected"]):
            return self._settle(op, attempt, "reconciled", item=item)
        if values == json.loads(attempt["base"]):
            return self._settle(op, attempt, "uncertain", item=item, detail="update_outcome_unknown")
        return self._settle(op, attempt, "conflict", item=item, detail="remote_fields_changed")

    def _project(self, op, payload, delivery, connection, route) -> str:
        provider = connection.transport
        item = provider.get_item(delivery["item_id"])
        current = _values(item)
        if not _matches(delivery, item, payload, draft_content_type=connection.draft_content_type):
            return self._record(op, "conflict", "remote_identity_changed", current)
        if current != json.loads(delivery["verified"]):
            return self._record(op, "conflict", "remote_fields_changed", current)
        desired = connection.project(payload)
        if current == desired:
            return self._finish(op, current)
        step, value = _field_step(current, desired, connection.incomplete)
        expected = current.copy()
        if value is None:
            expected.pop(step, None)
        else:
            expected[step] = value
        attempt = self._intent(op, delivery["board_signature"], step, current, expected)
        if attempt is None:
            return "continue"
        try:
            updated = provider.set_field(
                item.id, step, value, expected=item, before_send=self._before_send(op, route, connection, attempt),
            )
        except _Superseded:
            return self._settle(op, attempt, "not_sent", detail="superseded_before_dispatch")
        except TaskError as error:
            return self._settle(op, attempt, "not_sent", detail=error.code, blocked=True)
        except ConcurrentEdit as error:
            return self._settle(op, attempt, "conflict", item=error.item, detail="remote_fields_changed")
        except MutationUncertain:
            return self._settle(op, attempt, "uncertain", detail="mutation_uncertain")
        except ConfigurationError:
            return self._settle(op, attempt, "not_sent", detail=self._route_code(route, "configuration"), blocked=True)
        except ReadError:
            return self._settle(op, attempt, "not_sent", detail=self._route_code(route, "write_unavailable"))
        if not _matches(
            delivery, updated, payload, draft_content_type=connection.draft_content_type,
        ) or _values(updated) != expected:
            return self._settle(op, attempt, "conflict", item=updated, detail="remote_fields_changed")
        return self._settle(op, attempt, "confirmed", item=updated)

    def _finish(self, op: sqlite3.Row, values: dict) -> str:
        with self.store.transaction(write=True) as db:
            if not self._current(db, op):
                return "continue"
            db.execute("UPDATE task_deliveries SET confirmed=? WHERE task_id=?", (_json(values), op["task_id"]))
            self._status(db, op, "synced", None)
        return "done"
