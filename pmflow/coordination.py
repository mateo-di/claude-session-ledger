"""Coordinator lifecycle signals, applied to local tasks without network access.

A coordinator reports what it does as a version 1 signal. PM Flow resolves the objective by its
stable reference and records the change, its binding and its queued revision in one local
transaction. An ambiguous objective stays in local review for the coordinator to settle, so no
signal waits on an answer from the user.
"""

import hashlib
import json
import sqlite3

from pmflow.task_cli import CLOSE_EXAMPLE, _project, _route
from pmflow.task_policy import IDENTIFIER, TaskContext, TaskPolicy
from pmflow.task_store import Execution, TaskError, TaskStore, _title_key

KINDS = {
    "start": {"ref", "task", "title", "next_step", "project", "distinct_from", "distinct_reason"},
    "resume": {"ref", "task", "project"},
    "delegate": {"task", "child"},
    "progress": {"task", "next_step"},
    "block": {"task", "blocker", "unblock", "next_step"},
    "close": {"task", "evidence"},
}
REQUIRED = {"delegate": {"child"}, "progress": {"next_step"}, "block": {"blocker", "unblock"}, "close": {"evidence"}}
TEXT_FIELDS = ("title", "next_step", "distinct_reason", "blocker", "unblock", "evidence")
SCHEMA = (
    # A stable reference names one task per destination, so projects on other boards can reuse it.
    """CREATE TABLE IF NOT EXISTS task_references (
        profile TEXT NOT NULL, destination TEXT NOT NULL, reference TEXT NOT NULL,
        task_id TEXT NOT NULL REFERENCES tasks(id), PRIMARY KEY (profile, destination, reference)
    )""",
    """CREATE TABLE IF NOT EXISTS task_signals (
        profile TEXT NOT NULL, signal_id TEXT NOT NULL, digest TEXT NOT NULL, action TEXT NOT NULL,
        task_id TEXT NOT NULL REFERENCES tasks(id), previous TEXT, PRIMARY KEY (profile, signal_id)
    )""",
    """CREATE TABLE IF NOT EXISTS task_reviews (
        profile TEXT NOT NULL, destination TEXT NOT NULL, scope TEXT NOT NULL, objective TEXT NOT NULL,
        candidates TEXT NOT NULL, PRIMARY KEY (profile, destination, scope, objective)
    )""",
)


def _identifier(value: object) -> bool:
    return isinstance(value, str) and bool(IDENTIFIER.fullmatch(value))


def _parse(signal: object, policy: TaskPolicy, context: TaskContext) -> dict:
    if (not isinstance(signal, dict) or type(signal.get("v")) is not int or signal["v"] != 1
            or not isinstance(signal.get("kind"), str) or signal["kind"] not in KINDS):
        raise TaskError("invalid_signal", "Use a JSON object with v=1, a unique id and a known kind. "
                        "See pm task coordinate --help.")
    kind = signal["kind"]
    fields = {key: value for key, value in signal.items() if key not in ("v", "id", "kind")}
    distinct = fields.get("distinct_from", [])
    if (not _identifier(signal.get("id")) or fields.keys() - KINDS[kind] or REQUIRED.get(kind, set()) - fields.keys()
            or (kind == "start" and not fields.keys() & {"ref", "task", "title"})
            or any(not _identifier(fields[name]) for name in ("task", "child") if name in fields)
            or ("project" in fields and (not isinstance(fields["project"], str) or not fields["project"].strip()))
            or not isinstance(distinct, list) or not all(_identifier(key) for key in distinct)
            or any(not isinstance(fields[name], str) for name in TEXT_FIELDS if name in fields)):
        if kind == "close":
            raise TaskError("invalid_signal", "Use a unique id, optional task key and evidence as a plain string. "
                            f"Replace the values in this example {CLOSE_EXAMPLE}")
        allowed = ", ".join(sorted(KINDS[kind]))
        raise TaskError("invalid_signal", f"Check the {kind} signal. Allowed fields are v, id, kind, {allowed}. "
                        "See pm task coordinate --help.")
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


def _target(db: sqlite3.Connection, store: TaskStore, profile: str, execution: Execution, signal: dict,
            destination: str | None) -> dict | None:
    """The existing task a signal names: by key, issue, stable reference, or the execution's binding.

    A reference matches on the destination of the signal's project, or on any destination when
    the signal names no project, where a match on several destinations is ambiguous.
    """
    if "task" in signal and signal["kind"] != "delegate":
        return store._locate(db, profile, signal["task"])
    if "issue_url" in signal:
        try:
            return store._locate(db, profile, signal["issue_url"], destination)
        except TaskError as error:
            if error.code != "task_not_found":
                raise
            return None
    if "ref" in signal:
        rows = db.execute(
            """SELECT t.* FROM task_references r JOIN tasks t ON t.id=r.task_id WHERE r.profile=? AND r.reference=?
               AND (? IS NULL OR r.destination=?) ORDER BY t.rowid""",
            (profile, signal["ref"], destination, destination),
        ).fetchall()
        if len(rows) > 1:
            raise TaskError("ambiguous_reference", "The reference names tasks on several destinations. Name the project.",
                            [row["task_key"] for row in rows])
        return dict(rows[0]) if rows else None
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
        mapped = db.execute("SELECT task_id FROM task_references WHERE profile=? AND destination=? AND reference=?",
                            (profile, routed.destination, signal["ref"])).fetchone()
        if mapped and mapped[0] != task["id"]:
            raise TaskError("objective_conflict", "The stable reference already names another task.")
        db.execute("INSERT OR IGNORE INTO task_references VALUES (?, ?, ?, ?)",
                   (profile, routed.destination, signal["ref"], task["id"]))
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
    if bound is not None and bound["frozen"] and bound["id"] != task["id"]:
        raise TaskError("frozen_binding", "Worker task bindings are frozen at launch.")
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
                        actor=execution, **routed.store_args())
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
    # Routing can run Git, so it happens outside the write lock and is confirmed below.
    named = None
    if "project" in signal and "task" not in signal:
        project = _project(signal["project"], context, policy)
        named = _route(policy, context, project, targets)
    destination = named.destination if named else None
    for _ in range(3):
        with store.transaction(write=True) as db:
            for statement in SCHEMA:
                db.execute(statement)
            replay = _replay(db, store, context.profile, signal, digest)
            target = replay["task"] if replay else _target(db, store, context.profile, execution, signal, destination)
        # A replay passes the same route and scope checks before it returns any task data.
        if target is not None:
            project = target["project"]
            routed = _route(policy, context, project, targets)
            if routed.destination != target["destination"]:
                raise TaskError("route_changed", "The task's project now routes to another destination.")
            store._check_scope(target, routed.scope)
        elif signal["kind"] == "start":
            if named is None:
                project = _project(None, context, policy)
            routed = named or _route(policy, context, project, targets)
        elif signal.keys() & {"ref", "issue_url"}:
            raise TaskError("task_not_found", "No task matches that reference.")
        else:
            raise TaskError("missing_binding", "This execution has no task. Start or resume an objective first.")
        if replay:
            return replay
        with store.transaction(write=True) as db:
            if _replay(db, store, context.profile, signal, digest):
                continue  # The same signal was applied meanwhile; check it like any replay.
            current = _target(db, store, context.profile, execution, signal, destination)
            if (current or {}).get("id") != (target or {}).get("id"):
                continue  # Another coordinator settled the objective meanwhile.
            if current is not None:
                current = store._task(db, routed.profile, routed.destination, current["id"])
            if signal["kind"] == "delegate":
                child = Execution(execution.client, execution.session_id, signal["child"])
                result = {"action": "delegated", "child": signal["child"], "task": store._inherit(
                    db, child, execution, expected_reference=signal.get("task"), **routed.store_args(),
                )}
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
