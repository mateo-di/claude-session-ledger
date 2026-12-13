"""Durable task state and execution bindings, with a revisioned outbound queue."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import sqlite3
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import NamedTuple

from pmflow.paths import data_dir

SCHEMA_VERSION = 2
ACTIVE = ("in_progress", "in_review")
STATES = ("pending", *ACTIVE, "blocked", "paused", "done")
UPDATE_FIELDS = (
    "state", "next_step", "blocker", "unblock", "pause_reason", "pause_review_on", "evidence",
)
LOCAL_FIELDS = {"profile", "scope", "project", "title_key"}
SCHEMA = """
CREATE TABLE tasks (
    id TEXT PRIMARY KEY, task_key TEXT NOT NULL UNIQUE, profile TEXT NOT NULL,
    destination TEXT NOT NULL, scope TEXT NOT NULL, project TEXT NOT NULL,
    title TEXT NOT NULL, title_key TEXT NOT NULL, issue_url TEXT,
    revision INTEGER NOT NULL, state TEXT NOT NULL, next_step TEXT NOT NULL,
    blocker TEXT, unblock TEXT, pause_reason TEXT, evidence TEXT,
    started_on TEXT, progressed_on TEXT, followup_on TEXT, pause_review_on TEXT, closed_on TEXT,
    UNIQUE (destination, issue_url)
);
CREATE INDEX tasks_candidates ON tasks(profile, destination, scope, project, title_key);
CREATE TABLE task_outbox (
    id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
    revision INTEGER NOT NULL, destination TEXT NOT NULL, payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', profile TEXT NOT NULL, scope TEXT NOT NULL,
    context_id TEXT NOT NULL, origin_cwd TEXT, origin_category TEXT,
    origin_identity TEXT, policy_fingerprint TEXT, UNIQUE (task_id, revision)
);
CREATE INDEX task_outbox_destination ON task_outbox(destination, status);
CREATE TABLE task_requests (
    profile TEXT NOT NULL, request_id TEXT NOT NULL, digest TEXT NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(id), PRIMARY KEY (profile, request_id)
);
CREATE TABLE task_bindings (
    profile TEXT NOT NULL, client TEXT NOT NULL, session_id TEXT NOT NULL, execution_id TEXT NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(id), context_id TEXT NOT NULL, frozen INTEGER NOT NULL,
    PRIMARY KEY (profile, client, session_id, execution_id)
);
CREATE TABLE task_settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
"""
# Added without a schema version change, so existing stores gain it on their next write.
# It holds the task revision each launched worker last saw, so a late worker event cannot
# overwrite a newer change.
ORIGINS = """CREATE TABLE IF NOT EXISTS task_origins (
    profile TEXT NOT NULL, client TEXT NOT NULL, session_id TEXT NOT NULL, execution_id TEXT NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(id), revision INTEGER NOT NULL,
    PRIMARY KEY (profile, client, session_id, execution_id)
)"""


WORKER_LAUNCHES = """CREATE TABLE IF NOT EXISTS task_worker_launches (
    id TEXT PRIMARY KEY, profile TEXT NOT NULL, client TEXT NOT NULL, session_id TEXT NOT NULL,
    execution_id TEXT NOT NULL, task_id TEXT NOT NULL REFERENCES tasks(id), revision INTEGER NOT NULL,
    context_id TEXT NOT NULL
)"""


class TaskError(Exception):
    def __init__(self, code: str, message: str, details: list[str] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details


class Execution(NamedTuple):
    client: str
    session_id: str
    execution_id: str


class QueueOrigin(NamedTuple):
    cwd: str
    category: str | None
    directory_identity: str
    policy_fingerprint: str


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _new_id() -> str:
    from uuid import uuid4

    return str(uuid4())


def _title_key(title: str) -> str:
    import unicodedata

    return " ".join(unicodedata.normalize("NFKC", title).casefold().split())


def _followup(today: date) -> str:
    days = 0
    while days < 3:
        today += timedelta(days=1)
        days += today.weekday() < 5
    return today.isoformat()


def _settings(db: sqlite3.Connection) -> dict[str, str]:
    return dict(db.execute("SELECT name, value FROM task_settings"))


def _set_setting(db: sqlite3.Connection, name: str, value: str) -> None:
    db.execute(
        "INSERT INTO task_settings VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET value=excluded.value",
        (name, value),
    )


class TaskStore:
    """The transport can use transaction() for its own state and dispatch_lock() for sending."""

    def __init__(self, db_path: Path | None = None, *, now: Callable[[], date] | None = None) -> None:
        self.path = db_path if db_path is not None else data_dir() / "tasks.sqlite3"
        self.now = now or date.today

    @staticmethod
    def _check_file(path: Path) -> None:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise TaskError("storage_permissions", "Task state files must be regular and accessible only to their owner.")

    def _create_file(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            self._check_file(path)
        else:
            os.close(fd)

    @contextmanager
    def _lock(self, path: Path, wait: float) -> Iterator[None]:
        self._create_file(path)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        deadline = time.monotonic() + wait
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TaskError("storage_busy", "Task state is busy. Try again.") from None
                    time.sleep(0.01)
            yield
        finally:
            os.close(fd)

    @contextmanager
    def dispatch_lock(self, destination: str) -> Iterator[None]:
        if not destination:
            raise TaskError("invalid_destination", "A destination is required.")
        # One authorized board at a time. A newly configured destination must share the
        # same barrier so that pause cannot acknowledge while an older writer dispatches.
        with self._lock(self.path.with_suffix(".dispatch.lock"), 15):
            yield

    def _prepare(self, db: sqlite3.Connection) -> None:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            with self._lock(self.path.with_suffix(".schema.lock"), 0.15):
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version == 0:
                    db.execute("PRAGMA journal_mode=WAL")
                    db.execute("BEGIN IMMEDIATE")
                    for statement in SCHEMA.split(";"):
                        if statement.strip():
                            db.execute(statement)
                    db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                    db.commit()
                    version = SCHEMA_VERSION
        if version != SCHEMA_VERSION:
            raise TaskError("unsupported_schema", "Task database schema version is unsupported.")

    @contextmanager
    def transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        self._create_file(self.path)
        db = sqlite3.connect(self.path, timeout=0.15, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            self._prepare(db)
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        finally:
            db.close()

    def modes(self, destination: str | None = None) -> dict[str, str]:
        with self.transaction() as db:
            settings = _settings(db)
        sync = "paused"
        if destination is None or settings.get("sync_destination") == destination:
            sync = settings.get("sync_mode", "paused")
        return {"hook_mode": settings.get("hook_mode", "observe"), "sync_mode": sync}

    def hook_state(self, destination: str | None, execution: Execution | None) -> tuple[str, dict | None]:
        """Read the hook mode and its internal personal binding in a single snapshot.

        The binding counts only on the given destination; None accepts a binding on any destination.
        """
        with self.transaction() as db:
            setting = db.execute("SELECT value FROM task_settings WHERE name='hook_mode'").fetchone()
            row = self._bound(db, execution, "personal") if execution is not None else None
        mode = setting["value"] if setting is not None else "observe"
        return mode, dict(row) if row is not None and destination in (None, row["destination"]) else None

    def set_modes(
        self, *, destination: str, hook_mode: str | None = None, sync_mode: str | None = None,
    ) -> dict[str, str]:
        if hook_mode not in (None, "observe", "enforce") or sync_mode not in (None, "paused", "manual", "auto"):
            raise TaskError("invalid_mode", "Invalid hook or synchronization mode.")
        if sync_mode is not None:
            with self.dispatch_lock(destination), self.transaction(write=True) as db:
                _set_setting(db, "sync_destination", destination)
                _set_setting(db, "sync_mode", sync_mode)
                if hook_mode:
                    _set_setting(db, "hook_mode", hook_mode)
        elif hook_mode:
            with self.transaction(write=True) as db:
                _set_setting(db, "hook_mode", hook_mode)
        return self.modes(destination)

    @staticmethod
    def _task(db: sqlite3.Connection, profile: str, destination: str, reference: str) -> dict:
        row = db.execute(
            """SELECT * FROM tasks WHERE profile=? AND destination=?
               AND (id=? OR task_key=? OR issue_url=?)""",
            (profile, destination, reference, reference.upper(), reference),
        ).fetchone()
        if row is None:
            raise TaskError("task_not_found", "No task matches that reference.")
        return dict(row)

    @staticmethod
    def _locate(db: sqlite3.Connection, profile: str, reference: str, destination: str | None = None) -> dict:
        rows = db.execute(
            """SELECT * FROM tasks WHERE profile=? AND (id=? OR task_key=? OR issue_url=?)
               AND (? IS NULL OR destination=?) ORDER BY rowid""",
            (profile, reference, reference.upper(), reference, destination, destination),
        ).fetchall()
        if not rows:
            raise TaskError("task_not_found", "No task matches that reference.")
        if len(rows) > 1:
            raise TaskError("ambiguous_reference", "The reference matches tasks on several destinations.",
                            [row["task_key"] for row in rows])
        return dict(rows[0])

    def locate(
        self, profile: str, *, reference: str | None = None, execution: Execution | None = None,
    ) -> dict | None:
        """Find a task on any destination by reference, or the task an execution is bound to."""
        with self.transaction() as db:
            if reference is not None:
                return self._locate(db, profile, reference)
            row = self._bound(db, execution, profile) if execution is not None else None
        return {key: value for key, value in dict(row).items() if key not in ("context_id", "frozen")} if row else None

    @staticmethod
    def _bound(db: sqlite3.Connection, execution: Execution, profile: str) -> sqlite3.Row | None:
        return db.execute(
            """SELECT t.*, b.context_id, b.frozen FROM task_bindings b JOIN tasks t ON t.id=b.task_id
               WHERE b.profile=? AND b.client=? AND b.session_id=? AND b.execution_id=?""",
            (profile, execution.client, execution.session_id, execution.execution_id),
        ).fetchone()

    def _bind(
        self, db: sqlite3.Connection, task: dict, execution: Execution | None, context_id: str, *, frozen: bool = False,
    ) -> None:
        if execution is None:
            return
        old = self._bound(db, execution, task["profile"])
        if old and old["frozen"]:
            if old["id"] != task["id"] or old["context_id"] != context_id:
                raise TaskError("frozen_binding", "Worker task bindings are frozen at launch.")
            return
        db.execute(
            """INSERT INTO task_bindings VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(profile,client,session_id,execution_id) DO
               UPDATE SET task_id=excluded.task_id, context_id=excluded.context_id, frozen=excluded.frozen""",
            (task["profile"], execution.client, execution.session_id, execution.execution_id,
             task["id"], context_id, int(frozen)),
        )

    @staticmethod
    def _check_scope(task: dict, scope: str) -> None:
        if task["scope"] != scope:
            raise TaskError("scope_mismatch", "The task belongs to another repository or category.")

    def binding(
        self, execution: Execution, *, profile: str, destination: str, scope: str, context_id: str,
    ) -> dict | None:
        with self.transaction() as db:
            row = self._bound(db, execution, profile)
        if row is None or (row["destination"], row["scope"], row["context_id"]) != (destination, scope, context_id):
            return None
        return {key: value for key, value in dict(row).items() if key not in ("context_id", "frozen")}

    def inherit(
        self, worker: Execution, parent: Execution, *, profile: str, destination: str, scope: str,
        context_id: str, expected_reference: str | None = None, launch_id: str | None = None,
        require_unambiguous: bool = False,
    ) -> dict:
        with self.transaction(write=True) as db:
            return self._inherit(
                db, worker, parent, profile=profile, destination=destination, scope=scope,
                context_id=context_id, expected_reference=expected_reference, launch_id=launch_id,
                require_unambiguous=require_unambiguous,
            )

    def prepare_worker_launch(
        self, parent: Execution, *, profile: str, destination: str, scope: str, context_id: str,
    ) -> str:
        with self.transaction(write=True) as db:
            task = self._bound(db, parent, profile)
            if task is None or (task["destination"], task["scope"], task["context_id"]) != (destination, scope, context_id):
                raise TaskError("stale_binding", "Parent authorization changed before worker launch.")
            launch_id = _new_id()
            db.execute(WORKER_LAUNCHES)
            db.execute("INSERT INTO task_worker_launches VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (
                launch_id, profile, parent.client, parent.session_id, parent.execution_id, task["id"],
                task["revision"], context_id,
            ))
            return launch_id

    @staticmethod
    def _worker_launch(db: sqlite3.Connection, launch_id: str, parent: Execution, profile: str) -> sqlite3.Row | None:
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='task_worker_launches'").fetchone():
            return None
        return db.execute(
            """SELECT t.*, l.revision AS launch_revision, l.context_id FROM task_worker_launches l
               JOIN tasks t ON t.id=l.task_id WHERE l.id=? AND l.profile=? AND l.client=?
               AND l.session_id=? AND l.execution_id=?""",
            (launch_id, profile, parent.client, parent.session_id, parent.execution_id),
        ).fetchone()

    def worker_launch(self, launch_id: str, parent: Execution, profile: str) -> dict | None:
        with self.transaction() as db:
            row = self._worker_launch(db, launch_id, parent, profile)
            return dict(row) if row is not None else None

    def cancel_worker_launch(self, launch_id: str, parent: Execution, profile: str) -> None:
        with self.transaction(write=True) as db:
            if self._worker_launch(db, launch_id, parent, profile) is not None:
                db.execute("DELETE FROM task_worker_launches WHERE id=?", (launch_id,))

    def _inherit(
        self, db: sqlite3.Connection, worker: Execution, parent: Execution, *, profile: str, destination: str,
        scope: str, context_id: str, expected_reference: str | None = None, launch_id: str | None = None,
        require_unambiguous: bool = False,
    ) -> dict:
        if worker == parent:
            raise TaskError("invalid_execution", "Worker and parent execution must be different.")
        task = self._worker_launch(db, launch_id, parent, profile) if launch_id else self._bound(db, parent, profile)
        if task is None or (task["destination"], task["scope"]) != (destination, scope):
            raise TaskError("missing_binding", "No authorized worker launch in this scope.")
        if launch_id and task["context_id"] != context_id:
            raise TaskError("stale_binding", "The worker launch context changed.")
        if task["context_id"].partition(":")[0] != context_id.partition(":")[0]:
            raise TaskError("stale_binding", "Parent was bound under a different task policy.")
        if expected_reference and expected_reference not in (task["id"], task["task_key"]):
            raise TaskError("stale_binding", "Parent task changed before worker launch.")
        if require_unambiguous and db.execute(
            """SELECT 1 FROM task_bindings WHERE profile=? AND client=? AND session_id=?
               AND frozen=1 AND task_id!=? LIMIT 1""",
            (profile, parent.client, parent.session_id, task["id"]),
        ).fetchone():
            raise TaskError("ambiguous_parent", "Workers in this session are bound to another task.")
        result = {key: value for key, value in dict(task).items() if key not in ("context_id", "frozen", "launch_revision")}
        self._bind(db, result, worker, context_id, frozen=True)
        # A duplicate launch keeps the revision the worker first saw, so a stale worker stays stale.
        db.execute(ORIGINS)
        db.execute(
            """INSERT INTO task_origins VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(profile,client,session_id,execution_id)
               DO UPDATE SET task_id=excluded.task_id, revision=excluded.revision WHERE task_id!=excluded.task_id""",
            (profile, worker.client, worker.session_id, worker.execution_id, result["id"],
             task["launch_revision"] if launch_id else task["revision"]),
        )
        if launch_id:
            db.execute("DELETE FROM task_worker_launches WHERE id=?", (launch_id,))
        return result

    @staticmethod
    def _origin(db: sqlite3.Connection, execution: Execution | None, task: dict) -> tuple | None:
        """The launched worker's origin on this task, refused when someone else changed the task since."""
        if execution is None:
            return None
        db.execute(ORIGINS)
        key = (task["profile"], execution.client, execution.session_id, execution.execution_id)
        row = db.execute(
            "SELECT task_id, revision FROM task_origins WHERE profile=? AND client=? AND session_id=? AND execution_id=?",
            key,
        ).fetchone()
        if row is None or row["task_id"] != task["id"]:
            return None
        if row["revision"] != task["revision"]:
            raise TaskError("stale_signal", "The task changed after this worker last saw it.")
        return key

    @staticmethod
    def _request(
        db: sqlite3.Connection, profile: str, destination: str, request_id: str | None, digest: str,
    ) -> str | None:
        if request_id is None:
            return None
        row = db.execute(
            """SELECT r.digest, r.task_id, t.destination FROM task_requests r JOIN tasks t ON r.task_id=t.id
               WHERE r.profile=? AND r.request_id=?""", (profile, request_id),
        ).fetchone()
        if row and (row["digest"] != digest or row["destination"] != destination):
            raise TaskError("request_conflict", "The request ID was already used with different task data.")
        return row["task_id"] if row else None

    @staticmethod
    def _remember(db: sqlite3.Connection, task: dict, request_id: str | None, digest: str) -> None:
        if request_id is not None:
            db.execute("INSERT INTO task_requests VALUES (?, ?, ?, ?)",
                       (task["profile"], request_id, digest, task["id"]))

    @staticmethod
    def _queue(db: sqlite3.Connection, task: dict, context_id: str, origin: QueueOrigin | None) -> None:
        snapshot = {key: value for key, value in task.items() if key not in LOCAL_FIELDS}
        db.execute(
            """INSERT INTO task_outbox(id,task_id,revision,destination,payload,profile,scope,context_id,
                   origin_cwd,origin_category,origin_identity,policy_fingerprint)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (_new_id(), task["id"], task["revision"], task["destination"], _json(snapshot),
             task["profile"], task["scope"], context_id, origin.cwd if origin else None,
             origin.category if origin else None, origin.directory_identity if origin else None,
             origin.policy_fingerprint if origin else None),
        )

    def capture(
        self, *, profile: str, destination: str, scope: str, context_id: str, project: str,
        title: str, next_step: str, issue_url: str | None = None, state: str = "in_progress",
        request_id: str | None = None, distinct_from: list[str] | None = None,
        distinct_reason: str | None = None, execution: Execution | None = None,
        origin: QueueOrigin | None = None,
    ) -> dict:
        with self.transaction(write=True) as db:
            return self._capture(
                db, profile=profile, destination=destination, scope=scope, context_id=context_id,
                project=project, title=title, next_step=next_step, issue_url=issue_url, state=state,
                request_id=request_id, distinct_from=distinct_from, distinct_reason=distinct_reason,
                execution=execution, origin=origin,
            )

    def _capture(
        self, db: sqlite3.Connection, *, profile: str, destination: str, scope: str, context_id: str,
        project: str, title: str, next_step: str, issue_url: str | None = None, state: str = "in_progress",
        request_id: str | None = None, distinct_from: list[str] | None = None,
        distinct_reason: str | None = None, execution: Execution | None = None,
        origin: QueueOrigin | None = None,
    ) -> dict:
        if not title.strip() or not next_step.strip() or not project.strip():
            raise TaskError("required_fields", "Title, project or category, and next step are required.")
        if state not in ("pending", "in_progress"):
            raise TaskError("invalid_state", "Start a task as pending or in_progress.")
        title_key = _title_key(title)
        digest = hashlib.sha256(_json([
            "capture", destination, scope, project, title, next_step, issue_url, state,
            sorted(distinct_from or []), distinct_reason,
        ]).encode()).hexdigest()
        existing = self._request(db, profile, destination, request_id, digest)
        if existing:
            task = self._task(db, profile, destination, existing)
            # A replay can attach a fresh execution without restoring an older binding.
            if execution and self._bound(db, execution, profile) is None:
                self._bind(db, task, execution, context_id)
            return task
        if issue_url:
            row = db.execute(
                "SELECT * FROM tasks WHERE destination=? AND issue_url=?", (destination, issue_url),
            ).fetchone()
            if row:
                if row["profile"] != profile:
                    raise TaskError("scope_mismatch", "The issue belongs to another task scope.")
                task = dict(row)
                self._check_scope(task, scope)
                self._bind(db, task, execution, context_id)
                self._remember(db, task, request_id, digest)
                return task
        candidates = [
            row[0] for row in db.execute(
                """SELECT task_key FROM tasks WHERE profile=? AND destination=? AND scope=?
                   AND project=? AND title_key=? AND state!='done' ORDER BY rowid""",
                (profile, destination, scope, project, title_key),
            )
        ]
        if (candidates or distinct_from or distinct_reason) and (
            not distinct_reason or set(distinct_from or []) != set(candidates) or not candidates
        ):
            raise TaskError("candidate_conflict", "Select an existing task or explicitly distinguish it.", candidates)
        number = int(_settings(db).get("sequence", "0")) + 1
        _set_setting(db, "sequence", str(number))
        today = self.now()
        started = today.isoformat() if state == "in_progress" else None
        task = {
            "id": _new_id(), "task_key": f"PM-{number}", "profile": profile,
            "destination": destination, "scope": scope, "project": project, "title": title,
            "title_key": title_key, "issue_url": issue_url, "revision": 1, "state": state,
            "next_step": next_step, "blocker": None, "unblock": None, "pause_reason": None,
            "evidence": None, "started_on": started, "progressed_on": started,
            "followup_on": _followup(today) if started else None, "pause_review_on": None, "closed_on": None,
        }
        db.execute(
            """INSERT INTO tasks VALUES (:id,:task_key,:profile,:destination,:scope,:project,:title,
               :title_key,:issue_url,:revision,:state,:next_step,:blocker,:unblock,:pause_reason,:evidence,
               :started_on,:progressed_on,:followup_on,:pause_review_on,:closed_on)""", task,
        )
        self._queue(db, task, context_id, origin)
        self._bind(db, task, execution, context_id)
        self._remember(db, task, request_id, digest)
        return task

    def get(self, profile: str, destination: str, reference: str) -> dict:
        with self.transaction() as db:
            return self._task(db, profile, destination, reference)

    def resume(
        self, reference: str, *, profile: str, destination: str, scope: str, context_id: str,
        execution: Execution | None = None,
    ) -> dict:
        with self.transaction(write=execution is not None) as db:
            task = self._task(db, profile, destination, reference)
            self._check_scope(task, scope)
            self._bind(db, task, execution, context_id)
            return task

    def _changes(self, task: dict, changes: dict, *, reopen: bool, progress: bool) -> dict:
        if changes.keys() - set(UPDATE_FIELDS):
            raise TaskError("invalid_field", "Unknown task update field.")
        old_state = task["state"]
        new = {**task, **changes}
        state = new["state"]
        if state not in STATES:
            raise TaskError("invalid_state", "Unknown task state.")
        if reopen and (old_state != "done" or state != "in_progress" or not changes.get("next_step")):
            raise TaskError("invalid_transition", "Reopen a done task in_progress and provide a new next step.")
        if old_state == "done" and state != "done" and not reopen:
            raise TaskError("invalid_transition", "Use reopen to start a done task again.")
        if state != "done" and not new["next_step"]:
            raise TaskError("required_fields", "An open task requires a next step.")
        if state == "blocked" and not (new["blocker"] and new["unblock"]):
            raise TaskError("required_fields", "A blocked task requires a blocker and an unblock condition.")
        if state == "paused" and not new["pause_reason"]:
            raise TaskError("required_fields", "A paused task requires a pause reason.")
        if state in ("in_review", "done") and not (
            changes.get("evidence") if state != old_state else new["evidence"]
        ):
            raise TaskError("required_fields", "A task in review or done requires current evidence.")
        if state != "blocked":
            if changes.get("blocker") or changes.get("unblock"):
                raise TaskError("invalid_field", "Blocker fields require the blocked state.")
            new.update(blocker=None, unblock=None)
        if state != "paused":
            if changes.get("pause_reason") or changes.get("pause_review_on"):
                raise TaskError("invalid_field", "Pause fields require the paused state.")
            new.update(pause_reason=None, pause_review_on=None)
        if new["pause_review_on"]:
            try:
                new["pause_review_on"] = date.fromisoformat(new["pause_review_on"]).isoformat()
            except ValueError:
                raise TaskError("invalid_date", "Pause review date must be an ISO date.") from None
        today = self.now()
        if state in ACTIVE and not new["started_on"]:
            new["started_on"] = today.isoformat()
        if progress or state != old_state or any(new[k] != task[k] for k in ("blocker", "unblock", "evidence")):
            new["progressed_on"] = today.isoformat()
            if new["started_on"]:
                new["followup_on"] = _followup(today)
        if state == "done":
            new["closed_on"] = task["closed_on"] or today.isoformat()
            new["next_step"] = ""
        else:
            new["closed_on"] = None
        return new

    def update(
        self, reference: str, *, profile: str, destination: str, scope: str, context_id: str,
        changes: dict, execution: Execution | None = None, request_id: str | None = None,
        reopen: bool = False, progress: bool = False, origin: QueueOrigin | None = None,
    ) -> dict:
        with self.transaction(write=True) as db:
            return self._update(
                db, reference, profile=profile, destination=destination, scope=scope, context_id=context_id,
                changes=changes, execution=execution, request_id=request_id, reopen=reopen,
                progress=progress, origin=origin,
            )

    def _update(
        self, db: sqlite3.Connection, reference: str, *, profile: str, destination: str, scope: str,
        context_id: str, changes: dict, execution: Execution | None = None, request_id: str | None = None,
        reopen: bool = False, progress: bool = False, origin: QueueOrigin | None = None,
        actor: Execution | None = None,
    ) -> dict:
        """Apply a change in an open transaction.

        execution must hold the task's binding; actor, when it differs, only identifies who reports it.
        """
        task = self._task(db, profile, destination, reference)
        self._check_scope(task, scope)
        if execution is not None:
            bound = self._bound(db, execution, profile)
            if bound is None or (bound["id"], bound["context_id"]) != (task["id"], context_id):
                raise TaskError("missing_binding", "Bind this task to the execution before updating it.")
        digest = hashlib.sha256(_json([
            "update", destination, scope, task["id"], changes, reopen, progress,
        ]).encode()).hexdigest()
        if self._request(db, profile, destination, request_id, digest):
            return task
        worker = self._origin(db, actor or execution, task)
        new = self._changes(task, changes, reopen=reopen, progress=progress)
        if new != task:
            new["revision"] += 1
            db.execute(
                """UPDATE tasks SET revision=:revision,state=:state,next_step=:next_step,blocker=:blocker,
                   unblock=:unblock,pause_reason=:pause_reason,evidence=:evidence,started_on=:started_on,
                   progressed_on=:progressed_on,followup_on=:followup_on,pause_review_on=:pause_review_on,
                   closed_on=:closed_on WHERE id=:id""", new,
            )
            self._queue(db, new, context_id, origin)
            if worker:
                db.execute("""UPDATE task_origins SET revision=? WHERE profile=? AND client=? AND session_id=?
                              AND execution_id=?""", (new["revision"], *worker))
        self._remember(db, new, request_id, digest)
        return new

    def list(
        self, profile: str, destination: str, *, view: str = "all", scope: str | None = None,
        query: str | None = None, project: str | None = None,
    ) -> list[dict]:
        sql = "SELECT * FROM tasks WHERE profile=? AND destination=?"
        params = [profile, destination]
        if scope:
            sql += " AND scope=?"
            params.append(scope)
        if project:
            sql += " AND project=?"
            params.append(project)
        if view == "followup":
            sql += " AND state IN ('in_progress','in_review') AND followup_on<=?"
            params.append(self.now().isoformat())
        elif view == "recent_done":
            sql += " AND state='done' AND closed_on>=?"
            params.append((self.now() - timedelta(days=14)).isoformat())
        elif view == "open":
            sql += " AND state!='done'"
        elif view in STATES:
            sql += " AND state=?"
            params.append(view)
        elif view != "all":
            raise TaskError("invalid_view", "Unknown task view.")
        if query:
            sql += " AND (task_key=? OR id=? OR issue_url=? OR instr(title_key,?)>0)"
            params.extend([query.upper(), query, query, _title_key(query)])
        with self.transaction() as db:
            return [dict(row) for row in db.execute(sql + " ORDER BY rowid", params)]

    def queue(self, profile: str, destination: str) -> list[dict]:
        with self.transaction() as db:
            return [dict(row) for row in db.execute(
                """SELECT o.id,t.task_key,o.revision,o.status,o.destination
                   FROM task_outbox o JOIN tasks t ON t.id=o.task_id
                   WHERE t.profile=? AND o.destination=? ORDER BY o.rowid""", (profile, destination),
            )]
