"""CLI handlers for the plugin-aware subcommands (resolve, digest, sweep, claims) and the
session-aware forms of session-start / session-end used when CLAUDE_CODE_SESSION_ID is set."""

import json
import os
import shlex
import sys
from pathlib import Path

from pmflow import digest, journal, paths, sessions, state
from pmflow import resolve as resolve_mod


def session_start_bound(args, project_path: Path, sid: str) -> None:
    sessions.claim(sid, sessions.pid_from_env(), os.getcwd(), None)
    data = state.read_json(project_path / ".pm-state.json")
    if data.get("version") != "3.0":
        print(f"WARN: .pm-state.json is not v3.0 (version: {data.get('version')}). Run 'migrate' first.", file=sys.stderr)

    if sessions.bind(sid, project_path, args.focus, on_ended=journal.enqueue_claim) == "already" and args.focus:
        with state.update(project_path) as data:
            if data.get("current_session") is None:
                raise state.Skip
            data["current_session"]["focus"] = args.focus

    data = state.read_json(project_path / ".pm-state.json")
    stats = data.get("stats", {})
    print(f"PM_PROJECT_NAME={project_path.name}")
    print(f"PM_PROJECT_DIR={project_path}")
    print("PM_SESSION_ACTIVE=true")
    print(f"PM_TOTAL_SESSIONS={stats.get('total_sessions', 0)}")
    print(f"PM_LAST_ACTIVITY={stats.get('last_activity')}")
    print(f"PM_STATUS={data.get('health', {}).get('status', 'active')}")
    focus = (data.get("current_session") or {}).get("focus")
    if focus:
        print(f"PM_SESSION_FOCUS={focus}")


def session_end_bound(args, project_path: Path, sid: str) -> bool:
    """Handle session-end through the claim; False means fall back to the legacy path."""
    claim = sessions.get_claim(sid)
    if not claim or claim.get("bound") != str(project_path):
        # This Claude session is not the one the project's PM session belongs to: never close it
        # underneath the sessions that are.
        live = len(sessions.live_others(project_path, sid))
        if live:
            print(f"Not closed: {live} live Claude session(s) attached")
            return True
        return False
    if state.read_json(project_path / ".pm-state.json").get("current_session") is None:
        return False

    # The claim ends here, so the job is queued here: the SessionEnd hook will find no claim to queue.
    result, info = sessions.detach_info(sid, args.summary or "Session ended", args.commits, args.todos,
                                        on_ended=journal.enqueue_claim)
    if result == "closed":
        print(f"Session ended: {info['duration']} min | {info['commits']} commits | {info['todos']} todos completed")
    elif result == "detached":
        print(f"Detached; {info['others']} session(s) still attached")
        if args.summary or args.commits is not None or args.todos is not None:
            print(f"Summary not recorded: {info['others']} session(s) still attached")
    else:
        return False
    return True


def _tiebreak_hint(res) -> str | None:
    """The commands that leave exactly one repo default among projects sharing a repository."""
    if res.reason != "ambiguous repository link":
        return None
    if res.defaults:
        lead = "several are the repo default; run the lines for every project except the one to keep:"
        flag, dirs = "--no-repo-default", res.defaults
    else:
        lead = "run ONE of these lines, for the project to keep as the repo default:"
        flag, dirs = "--repo-default", res.ambiguous
    return "\n".join([lead, *(f"  pm update-links {shlex.quote(str(d))} {flag}" for d in dirs)])


def cmd_resolve(args) -> None:
    res = resolve_mod.resolve(args.cwd or os.getcwd())
    hint, warnings = _tiebreak_hint(res), paths.config_warnings()
    if args.json_output:
        print(json.dumps({
            "project_dir": str(res.project_dir) if res.project_dir else None,
            "reason": res.reason,
            "ambiguous": [str(p) for p in res.ambiguous],
            "repo_root": res.repo_root,
            **({"hint": hint} if hint else {}),
            "warnings": warnings,
        }, indent=2))
        return
    print(f"project: {res.project_dir or 'none'}")
    print(f"reason: {res.reason}")
    if res.ambiguous:
        print("ambiguous: " + ", ".join(str(p) for p in res.ambiguous))
    if res.repo_root:
        print(f"repo_root: {res.repo_root}")
    if hint:
        print(f"hint: {hint}")
    for warning in warnings:
        print(f"warning: {warning}")


def cmd_digest(args) -> None:
    res = resolve_mod.resolve(args.cwd or os.getcwd())
    text = digest.build(os.environ.get("CLAUDE_CODE_SESSION_ID", ""), res, [])
    if text:
        print(text)


def cmd_sweep(args) -> None:
    # A manual sweep ends claims like the hook's, so it queues them like the hook's does.
    names = sessions.sweep(dry_run=args.dry_run, on_swept=journal.enqueue_claim)
    print(f"{'Would sweep' if args.dry_run else 'Swept'} {len(names)} project(s)")
    for name in names:
        print(f"  {name}")


def cmd_claims(args) -> None:
    for c in sessions.claims_list():
        print(f"{c['session_id']}  pid={c.get('claude_pid')}  alive={sessions.claim_alive(c)}  "
              f"bound={c.get('bound') or '-'}  cwd={c.get('cwd')}")


def cmd_journal(args) -> None:
    if args.action == "run":
        sys.exit(journal.run())
    if args.action == "status":
        st = journal.status()
        print(f"queued: {len(st['queued'])}  running: {len(st['running'])}  failed: {len(st['failed'])}")
        for name in st["queued"]:
            print(f"  queued   {name}")
        for name in st["running"]:
            print(f"  running  {name}")
        for name, attempts, error in st["failed"]:
            print(f"  failed   {name}  attempts={attempts}  {error}")
        print(f"budget: ${st['spent_today']:.2f} of ${st['daily_cap']:.2f} today"
              + ("  (reached: queued jobs wait for tomorrow)" if st["capped"] else ""))
        return
    if args.action == "owns":
        if not args.job:
            print("ERROR: owns needs a project directory", file=sys.stderr)
            sys.exit(2)
        code, message = journal.owns(os.environ.get("CLAUDE_CODE_SESSION_ID"), args.job)
        print(message)
        sys.exit(code)
    if not args.job:
        print(f"ERROR: {args.action} needs a job name (see `pm journal status`)", file=sys.stderr)
        sys.exit(2)
    if args.action == "drop":
        if not journal.drop(args.job):
            print(f"ERROR: no failed job matches {args.job}", file=sys.stderr)
            sys.exit(1)
        print(f"Dropped {args.job}")
        return
    outcome = journal.retry(args.job)
    if outcome is None:
        print(f"ERROR: no failed job matches {args.job}", file=sys.stderr)
        sys.exit(1)
    if outcome == "queued":
        print("Worker busy: the job is queued and runs when the current drain reaches it")


def cmd_correct(args) -> None:
    project = Path(args.project).resolve() if args.project else resolve_mod.resolve(os.getcwd()).project_dir
    if not project or not (project / state.STATE_NAME).is_file():
        print("ERROR: no project here; pass --project DIR (a folder with a .pm-state.json)", file=sys.stderr)
        sys.exit(1)
    try:
        print(journal.correct(args.wrong, args.right, args.context, project))
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)


def cmd_supersede(args) -> None:
    try:
        print(journal.supersede(args.note, args.by))
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)


def cmd_migrate(args) -> None:
    from pmflow import migrate

    migrate.dispatch_cli(args)


def _register_migrate(subparsers) -> None:
    existing = subparsers.choices.get("migrate")
    if existing is None:
        p_migrate = subparsers.add_parser("migrate", help="Migrate tracking boards or state files")
        migrate_targets = p_migrate.add_subparsers(dest="migrate_target", required=True)
    else:
        migrate_targets = existing.add_subparsers(dest="migrate_target", required=False)

    p_gh_linear = migrate_targets.add_parser(
        "github-to-linear",
        help="Non-destructively export, plan, or duplicate GitHub Projects boards into Linear",
    )
    actions = p_gh_linear.add_subparsers(dest="migrate_action", required=True)

    p_export = actions.add_parser(
        "export",
        help="Read-only export of GitHub Projects boards (zero GitHub mutations)",
    )
    export_src = p_export.add_mutually_exclusive_group()
    export_src.add_argument(
        "--portfolio-config",
        metavar="PATH",
        help="Path to portfolio.toml (default: ~/.config/pm-flow/portfolio.toml)",
    )
    export_src.add_argument(
        "--from-portfolio-snapshot",
        nargs="?",
        const="",
        default=None,
        metavar="PATH",
        help="Build offline export from portfolio.json snapshot (default: ~/.local/state/pm-flow/portfolio.json)",
    )
    p_export.add_argument("--output", metavar="PATH", help="Write private 0600 JSON export to PATH")
    p_export.add_argument("--json", dest="json_output", action="store_true", help="Output structured JSON")
    p_export.set_defaults(func=cmd_migrate)

    for action_name, help_text in (
        ("plan", "Dry-run migration plan and Linear Free quota check (zero remote writes)"),
        ("apply", "Idempotently duplicate exported GitHub Projects boards into Linear (dry-run without --apply)"),
    ):
        p_act = actions.add_parser(action_name, help=help_text)
        p_act.add_argument("--source", required=True, metavar="PATH", help="Path to exported GitHub Projects JSON")
        p_act.add_argument("--team-id", required=True, metavar="ID", help="Target Linear Team ID")
        p_act.add_argument(
            "--account",
            default="linear-workspace",
            metavar="SLUG",
            help="Linear workspace URL key / account slug (default: linear-workspace)",
        )
        p_act.add_argument(
            "--api-key-env",
            default="LINEAR_API_KEY",
            metavar="VAR",
            help="Environment variable holding the Linear API key (default: LINEAR_API_KEY)",
        )
        done_mode = p_act.add_mutually_exclusive_group()
        done_mode.add_argument(
            "--archive-done",
            action="store_true",
            help="Migrate done items and immediately archive them via issueArchive",
        )
        done_mode.add_argument(
            "--skip-done",
            action="store_true",
            help="Skip done items completely during migration",
        )
        p_act.add_argument(
            "--manifest",
            metavar="PATH",
            help="Path to private migration manifest JSON (default: ~/.local/state/pm-flow/migration-github-to-linear.json)",
        )
        p_act.add_argument(
            "--allow-over-free-limit",
            action="store_true",
            help="Allow migration even if projected active issues exceed Linear Free limit (250)",
        )
        if action_name == "apply":
            p_act.add_argument(
                "--apply",
                action="store_true",
                help="Execute writes to Linear (without --apply, runs in safe dry-run mode)",
            )
        p_act.add_argument("--json", dest="json_output", action="store_true", help="Output structured JSON")
        p_act.set_defaults(func=cmd_migrate)


def register(subparsers) -> None:
    from pmflow import task_cli

    task_cli.register(subparsers)
    _register_migrate(subparsers)

    p = subparsers.add_parser("resolve", help="Show which project a directory belongs to")
    p.add_argument("cwd", nargs="?", help="Directory (default: current)")
    p.add_argument("--json", dest="json_output", action="store_true", help="Output as JSON")
    p.set_defaults(func=cmd_resolve)

    p = subparsers.add_parser("digest", help="Print the SessionStart digest for a directory")
    p.add_argument("cwd", nargs="?", help="Directory (default: current)")
    p.set_defaults(func=cmd_digest)

    p = subparsers.add_parser("sweep", help="Close sessions whose Claude process is gone")
    p.add_argument("--dry-run", action="store_true", help="List what would be closed without writing")
    p.set_defaults(func=cmd_sweep)

    p = subparsers.add_parser("claims", help="List Claude session claims")
    p.set_defaults(func=cmd_claims)

    p = subparsers.add_parser("journal", help="Run or inspect the journal queue")
    p.add_argument("action", choices=["run", "status", "retry", "drop", "owns"])
    p.add_argument("job", nargs="?", help="Failed job name (retry, drop) or project directory (owns)")
    p.set_defaults(func=cmd_journal)

    p = subparsers.add_parser("correct", help="Record a correction in Basic Memory")
    p.add_argument("--wrong", required=True, help="What was believed or done wrong")
    p.add_argument("--right", required=True, help="What is right")
    p.add_argument("--context", help="Where it applies")
    p.add_argument("--project", help="Project directory (default: resolved from the current directory)")
    p.set_defaults(func=cmd_correct)

    p = subparsers.add_parser("supersede", help="Mark a Basic Memory note as superseded")
    p.add_argument("note", help="Old note: permalink or path under ~/projects")
    p.add_argument("--by", required=True, help="Replacing note: permalink or path")
    p.set_defaults(func=cmd_supersede)
