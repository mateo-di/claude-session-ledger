"""The local pm task subcommands and their structured output."""

import argparse
import json
import math
import os
import re
import sqlite3
import stat
import sys
from pathlib import Path

from pmflow import paths
from pmflow.hook_event import KINDS
from pmflow.task_policy import (
    HOOK_CLIENTS,
    IDENTIFIER,
    TEXT_FIELDS,
    TaskContext,
    TaskPolicy,
)
from pmflow.task_store import STATES, UPDATE_FIELDS, Execution, TaskError, TaskStore

CLOSE_EXAMPLE = '{"v":1,"id":"close-1","kind":"close","task":"PM-1","evidence":"Tests passed"}'
CLIENTS = (*HOOK_CLIENTS, "herdr")
VIEWS = ("all", "open", "followup", "recent_done", *STATES)
HOOK_EVENTS = tuple(KINDS)
HOOK_ROUTES = (
    "unsupported", "unknown_context", "changed_context", "category_required", "outside_scope",
    "worker_unbound", "worker_launch", "bound", "unbound", "checkpoint", "unbound_checkpoint",
    "opaque", "identity_unverified", "native_edit", "unavailable", "lifecycle",
)


def _read_hook_json(path: Path, limit: int) -> dict:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > limit:
            raise ValueError
        payload = stream.read(limit + 1)
    if len(payload) > limit:
        raise ValueError
    parsed = json.loads(payload)
    if not isinstance(parsed, dict):
        raise TypeError
    return parsed


def _checkpoint_counts(path: Path) -> dict:
    try:
        checkpoints = _read_hook_json(path, 32768).get("checkpoints")
        if not isinstance(checkpoints, list) or len(checkpoints) > 128:
            raise ValueError
        times = []
        for checkpoint in checkpoints:
            if not isinstance(checkpoint, dict):
                raise TypeError
            seen = checkpoint.get("seen_at")
            execution = checkpoint.get("execution")
            if (type(seen) not in (int, float) or not 0 < seen < math.inf
                    or not isinstance(execution, str) or not re.fullmatch(r"[a-f0-9]{64}", execution)):
                raise ValueError
            times.append(seen)
    except FileNotFoundError:
        times = []
    except (OSError, TypeError, ValueError, RecursionError):
        return {"unbound_checkpoints": None, "last_unbound_checkpoint_at": None}
    return {"unbound_checkpoints": len(times), "last_unbound_checkpoint_at": max(times, default=None)}


def _hook_observations(hook_mode: str) -> dict:
    result = {}
    data_dir = paths.data_dir()
    for client in HOOK_CLIENTS:
        path = data_dir / f"task-hook-{client}.json"
        try:
            observation = _read_hook_json(path, 4096)
            seen = observation.get("seen_at")
            event = observation.get("event")
            decision = observation.get("decision")
            route = observation.get("route")
            enabled = observation.get("enabled")
            if (
                type(seen) not in (int, float) or not 0 < seen < math.inf
                or event not in (None, *HOOK_EVENTS) or decision not in ("observe", "blocked", "allow")
                or route not in HOOK_ROUTES or type(enabled) is not bool
            ):
                raise ValueError
        except FileNotFoundError:
            result[client] = {"status": "unseen", "effective_mode": "unknown"}
        except (OSError, TypeError, ValueError, RecursionError):
            result[client] = {"status": "unreadable", "effective_mode": "unknown"}
        else:
            result[client] = {
                "status": "observed", "seen_at": seen, "event": event, "decision": decision,
                "route": route, "enabled": enabled, "effective_mode": hook_mode if enabled else "observe",
            }
        result[client].update(_checkpoint_counts(data_dir / f"task-hook-omissions-{client}.json"))
    return result


def _execution(args: argparse.Namespace) -> Execution | None:
    client = args.client or os.environ.get("PM_TASK_CLIENT")
    session = args.session or os.environ.get("PM_TASK_SESSION_ID")
    execution = args.execution or os.environ.get("PM_TASK_EXECUTION_ID") or session
    if not (client or session or execution):
        return None
    if (client not in CLIENTS or not session or not execution
            or not IDENTIFIER.fullmatch(session) or not IDENTIFIER.fullmatch(execution)):
        raise TaskError("invalid_execution", "Specify a supported client and valid session and execution identifiers.")
    return Execution(client, session, execution)


def _project(explicit: str | None, context: TaskContext, policy: TaskPolicy) -> str:
    if explicit is None and context.category:
        return context.category
    roots = paths.projects_roots()
    if not roots:
        raise TaskError("project_required", "A personal PM project root must be configured.")
    root = roots[0].resolve()
    if explicit:
        project = (root / explicit).expanduser().resolve()
    else:
        from pmflow import resolve

        result = resolve.resolve(str(context.cwd))
        project = result.project_dir.resolve() if result.project_dir else None
    if (project is None or not project.is_relative_to(root) or project == root
            or any(project.is_relative_to(excluded) for excluded in policy.excluded_roots)
            or not IDENTIFIER.fullmatch(project.name)
            or not (project / ".pm-state.json").is_file()):
        raise TaskError("project_required", "Select an existing personal PM project explicitly.")
    return project.relative_to(root).as_posix()


def _destinations(policy: TaskPolicy) -> tuple[str, ...]:
    """Every destination the policy routes tasks to, its default first."""
    return tuple(dict.fromkeys((policy.destination, *(policy.tracking_destinations or ()))))


def _route(policy: TaskPolicy, context: TaskContext, project: str, targets: tuple = ()) -> TaskContext:
    """The context on the destination the policy routes the stored PM project to."""
    return policy.context(context.cwd, category=context.category, targets=targets, project=project)


def _existing(
    store: TaskStore, policy: TaskPolicy, context: TaskContext, targets: tuple = (), *,
    reference: str | None = None, execution: Execution | None = None,
) -> TaskContext:
    """Keep an existing task on the route of its own project, wherever the current directory routes."""
    task = store.locate(context.profile, reference=reference, execution=execution)
    if task is None:
        return context
    routed = _route(policy, context, task["project"], targets)
    if routed.destination != task["destination"]:
        raise TaskError("route_changed", "The task's project now routes to another destination.")
    return routed


def _public(task: dict) -> dict:
    return {key: value for key, value in task.items() if key not in ("scope", "title_key")}


def _board_url(policy: TaskPolicy, destination: str) -> str | None:
    if isinstance(policy, TaskPolicy):
        return policy.board_url_for(destination)
    route = policy.tracking_destination(destination)
    if route.board_url is not None:
        return route.board_url
    if getattr(route, "seal", None) is None and destination == policy.destination:
        return policy.board_url
    return None


def _run(args: argparse.Namespace) -> dict:
    command: str = args.task_command
    if command == "providers":
        from pmflow.task_provider import default_registry

        registry, warnings = default_registry()
        return {"providers": registry.describe(), "warnings": warnings}

    from pmflow.task_sync import TaskSync

    store = TaskStore()
    if command == "diagnose":
        try:
            destination = TaskPolicy.load().destination
        except TaskError as error:
            modes = {**store.modes(), "sync_mode": "paused"}
            return {"modes": modes, "hooks": _hook_observations(modes["hook_mode"]), "policy": error.code}
        modes = store.modes(destination)
        return {"modes": modes, "hooks": _hook_observations(modes["hook_mode"])}

    policy = TaskPolicy.load()
    targets = tuple(args.target)
    context = policy.context(Path.cwd(), category=args.category, targets=targets)
    binding = _execution(args)
    reference = getattr(args, "reference", None)
    if reference and reference.startswith("https://"):
        reference = policy.issue_url(reference, context)
    if getattr(args, "request_id", None) is not None and not IDENTIFIER.fullmatch(args.request_id):
        raise TaskError("invalid_request_id", "The request ID must contain only letters, digits, dots, underscores or dashes.")
    if reference or (command == "status" and binding):
        context = _existing(store, policy, context, targets, reference=reference, execution=binding)
    scope = context.store_args()

    if command == "coordinate":
        from pmflow.coordination import apply

        try:
            signal = json.loads(args.signal)
        except ValueError:
            raise TaskError("invalid_signal", "The coordinator signal must be a JSON object.") from None
        result = apply(signal, store=store, policy=policy, context=context, execution=binding, targets=targets)
        return {**result, "task": _public(result["task"]) if result["task"] else None}

    if command in ("start", "link"):
        issue = policy.issue_url(args.issue, context) if command == "link" else None
        reason = policy.text("distinct_reason", args.distinct_reason) if args.distinct_reason else None
        project = _project(args.project, context, policy)
        routed = _route(policy, context, project, targets)
        task = store.capture(
            **routed.store_args(), project=project,
            title=policy.text("title", args.title), next_step=policy.text("next_step", args.next_step),
            issue_url=issue, state=args.state, request_id=args.request_id,
            distinct_from=args.distinct_from, distinct_reason=reason, execution=binding, origin=routed.origin,
        )
        return {"task": _public(task)}

    if command == "resume":
        return {"task": _public(store.resume(reference, execution=binding, **scope))}

    if command == "open":
        task = store.resume(reference, **scope)
        url = (policy.issue_url(task["issue_url"], context) if task["issue_url"]
               else _board_url(policy, task["destination"]))
        return {"task_key": task["task_key"], "url": url, "kind": "issue" if task["issue_url"] else "board"}

    if command == "update":
        changes = {name: getattr(args, name) for name in UPDATE_FIELDS if getattr(args, name) is not None}
        for field in set(TEXT_FIELDS) & changes.keys():
            changes[field] = policy.text(field, changes[field])
        task = store.update(reference, changes=changes, execution=binding,
                            request_id=args.request_id, progress=args.progress, reopen=args.reopen,
                            origin=context.origin, **scope)
        return {"task": _public(task)}

    if command == "status":
        task = (store.resume(reference, **scope) if reference else
                store.binding(binding, **scope) if binding else None)
        modes = store.modes(policy.destination)
        return {"task": _public(task) if task else None,
                "sync_status": TaskSync(store).status(task["id"], task["revision"]) if task else None,
                "modes": modes, "hooks": _hook_observations(modes["hook_mode"])}

    if command in ("list", "find"):
        filtering = {"view": args.view} if command == "list" else {"query": args.query, "scope": context.scope}
        if command == "find" and args.query.startswith("https://"):
            filtering["query"] = policy.issue_url(args.query, context)
        destinations = _destinations(policy)
        if args.project is not None:
            if not args.project.strip():
                raise TaskError("project_required", "Specify a nonempty PM project with --project.")
            filtering["project"] = _project(args.project, context, policy)
            destinations = (_route(policy, context, filtering["project"], targets).destination,)
        return {"tasks": [_public(task) for destination in destinations
                          for task in store.list(context.profile, destination, **filtering)]}

    if command == "queue":
        sync = TaskSync(store)
        return {"operations": [operation for destination in _destinations(policy)
                               for operation in sync.queue(context.profile, destination)],
                "sync_mode": store.modes(policy.destination)["sync_mode"]}

    if command == "sync":
        sync = TaskSync(store)
        if args.check:
            return sync.check()
        if args.audit is not None:
            return sync.audit(context.profile, context.destination, after=args.audit)
        return sync.sync(context.profile, automatic=args.automatic)

    if command == "reconcile":
        task = store.resume(reference, **scope)
        return TaskSync(store).reconcile(task["id"], context.destination, keep_local=args.keep_local)

    if command == "mode":
        if args.sync_mode == "auto" and not args.reviewed_queue:
            raise TaskError("queue_review_required", "Review the queue before enabling automatic synchronization.")
        return store.set_modes(destination=policy.destination, hook_mode=args.hook_mode, sync_mode=args.sync_mode)

    raise TaskError("unknown_command", "Unknown task command.")


def _emit_task_row(task: dict) -> None:
    print(f"{task['task_key']} [{task['state']}] {task['title']}")
    if task["state"] == "blocked":
        print(f"  Blocker: {task['blocker']}")
        print(f"  Unblock when: {task['unblock']}")


def _emit(result: dict, *, machine: bool) -> None:
    if machine:
        print(json.dumps({"ok": True, **result}, ensure_ascii=False))
    elif result.get("task"):
        task = result["task"]
        _emit_task_row(task)
        if task["next_step"]:
            print(f"Next: {task['next_step']}")
        if result.get("sync_status"):
            print(f"Sync: {result['sync_status']}")
    elif "tasks" in result:
        for task in result["tasks"]:
            _emit_task_row(task)
        if not result["tasks"]:
            print("No matching tasks.")
    elif "url" in result and "task_key" in result:
        print(f"{result['task_key']} {result['url'] or '(local only)'}")
    elif "providers" in result:
        for provider in result["providers"]:
            caps = ", ".join(provider["capabilities"])
            print(f"{provider['name']} (v{provider['version']}, {provider['source']}) [{caps}]")
            if provider["description"]:
                print(f"  {provider['description']}")
        for warning in result.get("warnings") or ():
            print(f"WARNING ({warning['entry_point']}): {warning['error']}", file=sys.stderr)
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))


def _dispatch(args: argparse.Namespace) -> None:
    try:
        result = _run(args)
    except (OSError, sqlite3.Error, RuntimeError):
        error = TaskError("storage_error", "Could not read or write local task state.")
    except TaskError as exc:
        error = exc
    else:
        _emit(result, machine=args.json_output)
        return
    if args.json_output:
        print(json.dumps({"ok": False, "error": {"code": error.code, "message": str(error),
                                                  "details": error.details}}, ensure_ascii=False))
    else:
        print(f"ERROR: {error}", file=sys.stderr)
        if error.details:
            print("Candidates: " + ", ".join(error.details), file=sys.stderr)
    raise SystemExit(1)


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("task", help="Capture and resume personal tasks")
    options = argparse.ArgumentParser(add_help=False)
    options.add_argument("--json", dest="json_output", action="store_true", help="Output structured JSON")
    options.add_argument("--category", help="Explicit personal category for tasks outside a Git worktree")
    options.add_argument("--target", action="append", default=[], help="Effective path to check (repeatable)")
    options.add_argument("--client", choices=CLIENTS)
    options.add_argument("--session")
    options.add_argument("--execution")
    commands = parser.add_subparsers(dest="task_command", required=True)
    parser.set_defaults(func=_dispatch)

    def command(name: str, help_text: str) -> argparse.ArgumentParser:
        return commands.add_parser(name, parents=[options], help=help_text)

    for verb, help_text in (("start", "Create a locally durable task"), ("link", "Link an authorized issue")):
        capture = command(verb, help_text)
        if verb == "link":
            capture.add_argument("issue")
        capture.add_argument("--title", required=True)
        capture.add_argument("--next-step", required=True)
        capture.add_argument("--project", help="Existing PM project directory or path relative to the personal PM root")
        capture.add_argument("--state", choices=("pending", "in_progress"), default="in_progress")
        capture.add_argument("--request-id")
        capture.add_argument("--distinct-from", action="append")
        capture.add_argument("--distinct-reason")

    command("resume", "Bind an existing task without changing its status").add_argument("reference")
    command("open", "Return the existing issue or the board URL plus local key").add_argument("reference")
    command("status", "Show the current or a specified task").add_argument("reference", nargs="?")
    command("diagnose", "Report local modes and last recognized task hook observations")
    command("providers", "List registered task tracking providers and their capabilities")
    coordinate = command("coordinate", "Apply a coordinator lifecycle signal locally")
    coordinate.add_argument("signal", help="JSON object with v=1, a unique id per event and kind")
    coordinate.formatter_class = argparse.RawDescriptionHelpFormatter
    coordinate.epilog = (
        "Use --client and --session to identify the coordinator. Reuse an id only on retry.\n"
        "start     ref, title and next_step for a new objective, optionally project\n"
        "resume    task or ref, optionally project\n"
        "delegate  child is the verified native execution ID of an unbound worker.\n"
        "          Never use a worker name or path. Automatic inheritance needs no delegate.\n"
        "progress  next_step\n"
        "block     blocker and unblock, optionally next_step\n"
        "close     evidence as a plain string\n\n"
        "For close, use task for a specific key or omit it for the current binding.\n"
        "Replace the example id, task and evidence with your own values.\n"
        f"  {CLOSE_EXAMPLE}"
    )
    listing = command("list", "List tasks across configured boards")
    listing.add_argument("--view", choices=VIEWS, default="all")
    listing.add_argument("--project", help="Limit results to this PM project on its configured board")
    command("queue", "Inspect the outbound queue without sending")
    sync_mode = command("sync", "Synchronize pending tasks with the configured board").add_mutually_exclusive_group()
    sync_mode.add_argument(
        "--automatic", action="store_true", help="Run only when automatic synchronization is enabled",
    )
    sync_mode.add_argument("--check", action="store_true", help="Verify the board and managed fields without sending")
    sync_mode.add_argument(
        "--audit", nargs="?", const=0, type=int, metavar="CURSOR",
        help="Read a page of published tasks and record drift locally, optionally from a previous cursor",
    )
    reconcile = command("reconcile", "Inspect a remote conflict or acknowledge it for local projection")
    reconcile.add_argument("reference")
    reconcile.add_argument("--keep-local", metavar="REVIEW_TOKEN")
    find = command("find", "Search the current task scope")
    find.add_argument("query")
    find.add_argument("--project")

    update = command("update", "Record a task transition or checkpoint")
    update.add_argument("reference")
    update.add_argument("--state", choices=STATES)
    for field in UPDATE_FIELDS:
        if field != "state":
            update.add_argument("--" + field.replace("_", "-"))
    update.add_argument("--progress", action="store_true", help="Record substantive progress")
    update.add_argument("--reopen", action="store_true")
    update.add_argument("--request-id")

    mode = command("mode", "Inspect or change hook and synchronization modes")
    mode.add_argument("--hook-mode", choices=("observe", "enforce"))
    mode.add_argument("--sync-mode", choices=("paused", "manual", "auto"))
    mode.add_argument("--reviewed-queue", action="store_true", help="Confirm review of pending revisions")
