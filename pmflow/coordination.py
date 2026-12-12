"""Coordinator lifecycle signals, applied to local tasks without network access.

A coordinator reports what it does as a version 1 signal. PM Flow resolves the objective by its
stable reference and records the change, its binding and its queued revision in one local
transaction. An ambiguous objective stays in local review for the coordinator to settle, so no
signal waits on an answer from the user.
"""

import hashlib
import json
import sqlite3

from pmflow.task_cli import _project, _route
from pmflow.task_policy import IDENTIFIER, TaskContext, TaskPolicy
from pmflow.task_store import Execution, TaskError, TaskStore, _title_key

KINDS = {
    "start": {"ref", "task", "title", "next_step", "project", "distinct_from", "distinct_reason"},
    "resume": {"ref", "task"},
    "delegate": {"task", "child"},
    "progress": {"task", "next_step"},
    "block": {"task", "blocker", "unblock", "next_step"},
    "close": {"task", "evidence"},
}
REQUIRED = {"delegate": {"child"}, "progress": {"next_step"}, "block": {"blocker", "unblock"}, "close": {"evidence"}}
TEXT_FIELDS = ("title", "next_step", "distinct_reason", "blocker", "unblock", "evidence")
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS task_objectives (
        profile TEXT NOT NULL, reference TEXT NOT NULL, task_id TEXT NOT NULL REFERENCES tasks(id),
        PRIMARY KEY (profile, reference)
    )""",
    """CREATE TABLE IF NOT EXISTS task_signals (
        profile TEXT NOT NULL, signal_id TEXT NOT NULL, digest TEXT NOT NULL, action TEXT NOT NULL,
        task_id TEXT NOT NULL REFERENCES tasks(id), previous TEXT, PRIMARY KEY (profile, signal_id)
    )""",
    """CREATE TABLE IF NOT EXISTS task_reviews (
        profile TEXT NOT NULL, destination TEXT NOT NULL, scope TEXT NOT NULL, objective TEXT NOT NULL,
        candidates TEXT NOT NULL, PRIMARY KEY (profile, destination, scope, objective)
    )""",
    # The task revision each delegated worker last saw, so its late events cannot overwrite newer status.
    """CREATE TABLE IF NOT EXISTS task_origins (
        profile TEXT NOT NULL, client TEXT NOT NULL, session_id TEXT NOT NULL, execution_id TEXT NOT NULL,
        task_id TEXT NOT NULL REFERENCES tasks(id), revision INTEGER NOT NULL,
        PRIMARY KEY (profile, client, session_id, execution_id)
    )""",
)


def _identifier(value: object) -> bool:
    return isinstance(value, str) and bool(IDENTIFIER.fullmatch(value))


def _parse(signal: object, policy: TaskPolicy, context: TaskContext) -> dict:
    if (not isinstance(signal, dict) or type(signal.get("v")) is not int or signal["v"] != 1
            or not isinstance(signal.get("kind"), str) or signal["kind"] not in KINDS):
        raise TaskError("invalid_signal", "Expected a version 1 coordinator signal of a known kind.")
    kind = signal["kind"]
    fields = {key: value for key, value in signal.items() if key not in ("v", "id", "kind")}
    distinct = fields.get("distinct_from", [])
    if (not _identifier(signal.get("id")) or fields.keys() - KINDS[kind] or REQUIRED.get(kind, set()) - fields.keys()
            or (kind == "start" and not fields.keys() & {"ref", "task", "title"})
            or any(not _identifier(fields[name]) for name in ("task", "child") if name in fields)
            or ("project" in fields and (not isinstance(fields["project"], str) or not fields["project"].strip()))
            or not isinstance(distinct, list) or not all(_identifier(key) for key in distinct)
            or any(not isinstance(fields[name], str) for name in TEXT_FIELDS if name in fields)):
        raise TaskError("invalid_signal", f"The {kind} signal has missing, unexpected or malformed fields.")
    for name in TEXT_FIELDS:
        if name in fields:
            fields[name] = policy.text(name, fields[name])
    ref = fields.pop("ref", None)
    if isinstance(ref, str) and ref.startswith("https://"):
        fields["issue_url"] = policy.issue_url(ref, context)
    elif ref is not None:
        if not _identifier(ref):
            raise TaskError("invalid_signal", "A stable reference is an identifier or an authorized issue URL.")
        fields["ref"] = ref
    return {"kind": kind, "id": signal["id"], **fields}


def _replay(db: sqlite3.Connection, store: TaskStore, profile: str, signal: dict, digest: str) -> dict | None:
    row = db.execute("SELECT * FROM task_signals WHERE profile=? AND signal_id=?", (profile, signal["id"])).fetchone()
    if row is None:
        return None
    if row["digest"] != digest:
        raise TaskError("signal_conflict", "The signal ID was already used with different data.")
    result = {"action": row["action"], "task": store._locate(db, profile, row["task_id"]), "replayed": True}
    if row["previous"]:
        result["previous"] = row["previous"]
    return result


def _target(db: sqlite3.Connection, store: TaskStore, profile: str, execution: Execution, signal: dict) -> dict | None:
    """The existing task a signal names: by key, issue, stable reference, or the execution's binding."""
    if "task" in signal and signal["kind"] != "delegate":
        return store._locate(db, profile, signal["task"])
    if "issue_url" in signal:
        try:
            return store._locate(db, profile, signal["issue_url"])
        except TaskError as error:
            if error.code != "task_not_found":
                raise
            return None
    if "ref" in signal:
        row = db.execute(
            "SELECT t.* FROM task_objectives o JOIN tasks t ON t.id=o.task_id WHERE o.profile=? AND o.reference=?",
            (profile, signal["ref"]),
        ).fetchone()
        return dict(row) if row else None
    if signal["kind"] == "start":
        return None
    row = store._bound(db, execution, profile)
    return {key: value for key, value in dict(row).items() if key not in ("context_id", "frozen")} if row else None


def _objective(db: sqlite3.Connection, store: TaskStore, routed: TaskContext, execution: Execution,
               signal: dict, task: dict | None, project: str) -> dict:
    profile = routed.profile
    previous = store._bound(db, execution, profile)
    objective = signal.get("ref") or ("title:" + _title_key(signal["title"]) if "title" in signal else None)
    if task is None:
        try:
            task = store._capture(
                db, **routed.store_args(), project=project, title=signal.get("title", ""),
                next_step=signal.get("next_step", ""), issue_url=signal.get("issue_url"),
                distinct_from=signal.get("distinct_from"), distinct_reason=signal.get("distinct_reason"),
                execution=execution, origin=routed.origin,
            )
        except TaskError as error:
            if error.code != "candidate_conflict":
                raise
            db.execute(
                """INSERT INTO task_reviews VALUES (?, ?, ?, ?, ?) ON CONFLICT(profile,destination,scope,objective)
                   DO UPDATE SET candidates=excluded.candidates""",
                (profile, routed.destination, routed.scope, objective, json.dumps(error.details)),
            )
            return {"action": "review", "task": None, "candidates": error.details}
        action = "captured"
    else:
        store._bind(db, task, execution, routed.context_id)
        action = "reused" if signal["kind"] == "start" else "resumed"
    if "ref" in signal:
        mapped = db.execute("SELECT task_id FROM task_objectives WHERE profile=? AND reference=?",
                            (profile, signal["ref"])).fetchone()
        if mapped and mapped[0] != task["id"]:
            raise TaskError("objective_conflict", "The stable reference already names another task.")
        db.execute("INSERT OR IGNORE INTO task_objectives VALUES (?, ?, ?)", (profile, signal["ref"], task["id"]))
    if objective:
        db.execute("DELETE FROM task_reviews WHERE profile=? AND destination=? AND scope=? AND objective=?",
                   (profile, routed.destination, routed.scope, objective))
    result = {"action": action, "task": task}
    if previous is not None and previous["id"] != task["id"]:
        result.update(action="switched", previous=previous["task_key"])
    if signal["kind"] == "resume":
        result["pending_operations"] = db.execute(
            "SELECT COUNT(*) FROM task_outbox WHERE task_id=? AND status!='synced'", (task["id"],),
        ).fetchone()[0]
        result["reviews"] = [
            {"objective": row["objective"], "candidates": json.loads(row["candidates"])}
            for row in db.execute(
                "SELECT objective, candidates FROM task_reviews WHERE profile=? AND destination=? AND scope=?"
                " ORDER BY objective", (profile, routed.destination, routed.scope),
            )
        ]
    return result


def _record(db: sqlite3.Connection, store: TaskStore, routed: TaskContext, execution: Execution,
            signal: dict, task: dict) -> dict:
    kind = signal["kind"]
    bound = store._bound(db, execution, routed.profile)
    worker = None
    if bound is not None and bound["frozen"]:
        if bound["id"] != task["id"]:
            raise TaskError("frozen_binding", "Worker task bindings are frozen at launch.")
        worker = (routed.profile, execution.client, execution.session_id, execution.execution_id)
        seen = db.execute("""SELECT revision FROM task_origins WHERE profile=? AND client=? AND session_id=?
                             AND execution_id=?""", worker).fetchone()
        # Every revision is queued with its snapshot, so the outbox holds the task's status history.
        if seen and db.execute(
            "SELECT COUNT(DISTINCT json_extract(payload, '$.state')) FROM task_outbox WHERE task_id=? AND revision>=?",
            (task["id"], seen[0]),
        ).fetchone()[0] > 1:
            raise TaskError("stale_signal", "The task changed status after this worker last saw it.")
    if task["state"] == "done":
        if kind != "close":
            raise TaskError("invalid_transition", "Reopen a done task explicitly before recording more work.")
        if signal["evidence"] != task["evidence"]:
            raise TaskError("invalid_transition", "The task is already done. Reopen it to record other evidence.")
        return {"action": "unchanged", "task": task}
    if kind == "progress":
        changes = {"next_step": signal["next_step"]}
        if task["state"] not in ("in_progress", "in_review"):
            changes["state"] = "in_progress"
    elif kind == "block":
        changes = {"state": "blocked", "blocker": signal["blocker"], "unblock": signal["unblock"]}
        if "next_step" in signal:
            changes["next_step"] = signal["next_step"]
    else:
        changes = {"state": "done", "evidence": signal["evidence"]}
    new = store._update(db, task["id"], changes=changes, progress=kind == "progress", origin=routed.origin,
                        **routed.store_args())
    if worker:
        db.execute("""UPDATE task_origins SET revision=? WHERE profile=? AND client=? AND session_id=?
                      AND execution_id=?""", (new["revision"], *worker))
    return {"action": "updated" if new["revision"] != task["revision"] else "unchanged", "task": new}


def apply(
    signal: object, *, store: TaskStore, policy: TaskPolicy, context: TaskContext,
    execution: Execution | None, targets: tuple = (),
) -> dict:
    """Apply one coordinator signal in the execution's current context.

    This is the entry point for the CLI and for native hooks. The result names the action taken
    and the task it applies to, or the candidates left in local review.
    """
    if execution is None:
        raise TaskError("invalid_execution", "A coordinator signal requires a verified execution identity.")
    signal = _parse(signal, policy, context)
    digest = hashlib.sha256(json.dumps(
        [{key: value for key, value in signal.items() if key != "id"}, context.scope,
         execution.client, execution.session_id, execution.execution_id],
        ensure_ascii=False, sort_keys=True,
    ).encode()).hexdigest()
    for _ in range(3):
        with store.transaction(write=True) as db:
            for statement in SCHEMA:
                db.execute(statement)
            replay = _replay(db, store, context.profile, signal, digest)
            target = replay["task"] if replay else _target(db, store, context.profile, execution, signal)
        # Routing can run Git, so it happens outside the write lock and is confirmed below. A replay
        # passes the same route and scope checks before it returns any task data.
        if target is not None:
            project = target["project"]
            routed = _route(policy, context, project, targets)
            if routed.destination != target["destination"]:
                raise TaskError("route_changed", "The task's project now routes to another destination.")
            store._check_scope(target, routed.scope)
        elif signal["kind"] == "start":
            project = _project(signal.get("project"), context, policy)
            routed = _route(policy, context, project, targets)
        elif signal.keys() & {"ref", "issue_url"}:
            raise TaskError("task_not_found", "No task matches that reference.")
        else:
            raise TaskError("missing_binding", "This execution has no task. Start or resume an objective first.")
        if replay:
            return replay
        with store.transaction(write=True) as db:
            if _replay(db, store, context.profile, signal, digest):
                continue  # The same signal was applied meanwhile; check it like any replay.
            current = _target(db, store, context.profile, execution, signal)
            if (current or {}).get("id") != (target or {}).get("id"):
                continue  # Another coordinator settled the objective meanwhile.
            if current is not None:
                current = store._task(db, routed.profile, routed.destination, current["id"])
            if signal["kind"] == "delegate":
                child = Execution(execution.client, execution.session_id, signal["child"])
                task = store._inherit(db, child, execution, expected_reference=signal.get("task"),
                                      **routed.store_args())
                db.execute("""INSERT INTO task_origins VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(profile,client,
                              session_id,execution_id) DO UPDATE SET task_id=excluded.task_id,
                              revision=excluded.revision""",
                           (routed.profile, child.client, child.session_id, child.execution_id, task["id"],
                            task["revision"]))
                result = {"action": "delegated", "child": signal["child"], "task": task}
            elif signal["kind"] in ("start", "resume"):
                result = _objective(db, store, routed, execution, signal, current, project)
            else:
                result = _record(db, store, routed, execution, signal, current)
            if result["task"] is not None:
                db.execute("INSERT INTO task_signals VALUES (?, ?, ?, ?, ?, ?)", (
                    context.profile, signal["id"], digest, result["action"], result["task"]["id"],
                    result.get("previous"),
                ))
            return result
    raise TaskError("storage_busy", "The objective kept changing during the signal. Try again.")
