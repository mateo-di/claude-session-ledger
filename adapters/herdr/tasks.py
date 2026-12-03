#!/usr/bin/env -S python3 -I
"""Open the PM Flow task popup for the current Herdr pane."""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

PM = Path(__file__).resolve().parents[2] / "bin" / "pm"
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
TASK_KEY = re.compile(r"PM-[1-9][0-9]*")
CLIENTS = {"claude", "codex", "opencode"}
VIEWS = ("open", "in_progress", "pending", "blocked", "followup", "recent_done", "paused", "in_review")
TOKEN = "pm_task"
TOKEN_TTL_MS = "30000"
MENU = "status · list [view] · start · resume PM-ID · open [PM-ID] · category NAME · quit"


class PopupError(Exception):
    """A PM Flow or Herdr command could not complete."""

    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Pane:
    pane_id: str
    terminal_id: str
    client: str
    session: str
    source: str
    cwd: Path


def reply(args: list[str], service: str, *, cwd: Path | None = None, quiet: bool = False) -> dict:
    try:
        response = subprocess.run(
            args, cwd=cwd, capture_output=True, encoding="utf-8", timeout=5, check=False,
        )
        if quiet and response.returncode == 0 and not response.stdout.strip():
            return {}
        result = json.loads(response.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        raise PopupError(f"Could not get a response from {service}.") from exc
    if not isinstance(result, dict):
        raise PopupError(f"Invalid response from {service}.")
    if response.returncode or result.get("ok") is False or result.get("error"):
        failure = result.get("error")
        if service == "PM Flow" and isinstance(failure, dict) and all(
            isinstance(failure.get(key), str) for key in ("message", "code")
        ):
            raise PopupError(failure["message"], failure["code"])
        raise PopupError(f"{service} could not complete the request.")
    return result


def herdr(*args: str) -> dict:
    return reply(
        [os.environ.get("HERDR_BIN_PATH") or "herdr", *args], "Herdr",
        quiet=args[:2] == ("pane", "report-metadata"),
    )


def pane_for(pane_id: str) -> Pane:
    response = herdr("pane", "get", pane_id)
    result = response.get("result")
    pane = result.get("pane") if isinstance(result, dict) else None
    session = pane.get("agent_session") if isinstance(pane, dict) else None
    if not isinstance(session, dict):
        raise PopupError("The pane has no native agent session.")
    cwd = pane.get("foreground_cwd")
    client = session.get("agent")
    if (
        pane.get("pane_id") != pane_id
        or any(not isinstance(pane.get(field), str) or not pane[field] for field in ("terminal_id", "agent"))
        or session.get("kind") != "id" or client != pane["agent"] or client not in CLIENTS
        or any(not isinstance(session.get(field), str) or not session[field] for field in ("source", "value"))
        or not IDENTIFIER.fullmatch(session["value"])
        or not isinstance(cwd, str) or not Path(cwd).is_absolute()
    ):
        raise PopupError("The pane has no verifiable native agent session and working directory.")
    return Pane(pane_id, pane["terminal_id"], client, session["value"], session["source"], Path(cwd))


def verify_pane(pane: Pane) -> None:
    if pane_for(pane.pane_id) != pane:
        raise PopupError("The pane session changed. Reopen the PM Flow popup.")


def task(pane: Pane, category: str | None, command: str, *args: str) -> dict:
    verify_pane(pane)
    command_line = [
        sys.executable, "-I", str(PM), "task", command, *args, "--json",
        "--client", pane.client, "--session", pane.session, "--execution", pane.session,
    ]
    if category:
        command_line.extend(("--category", category))
    result = reply(command_line, "PM Flow", cwd=pane.cwd)
    verify_pane(pane)
    return result


def report(pane: Pane, key: str | None, sequence: int) -> None:
    verify_pane(pane)
    if key and TASK_KEY.fullmatch(key):
        token = ("--token", f"{TOKEN}={key}", "--ttl-ms", TOKEN_TTL_MS)
    else:
        token = ("--clear-token", TOKEN)
    herdr(
        "pane", "report-metadata", pane.pane_id, "--source", "pm-flow", "--seq", str(sequence), *token,
    )


def current(pane: Pane, category: str | None) -> dict | None:
    sequence = time.monotonic_ns()
    row = task(pane, category, "status").get("task")
    report(pane, row["task_key"] if row else None, sequence)
    return row


def show(row: dict, *, details: bool = False) -> None:
    print(f"{row['task_key']}  [{row['state']}]  {row['title']}")
    if details:
        for key, label in (("next_step", "Next"), ("blocker", "Blocked by"), ("unblock", "Unblock")):
            if row.get(key):
                print(f"  {label} · {row[key]}")


def show_current(pane: Pane, category: str | None) -> None:
    row = current(pane, category)
    if not row:
        print("No task is bound to this pane's session.")
        return
    show(row, details=True)
    target = task(pane, category, "open", row["task_key"]).get("url")
    if target:
        print(f"  Link · {target}")
    queue = task(pane, category, "queue")
    entry = next(
        (value for value in reversed(queue["operations"]) if value["task_key"] == row["task_key"]), None,
    )
    if entry:
        print(f"  Sync · {entry['status']} ({queue['sync_mode']})")


def open_link(url: str) -> None:
    try:
        link = urlsplit(url)
    except ValueError as exc:
        raise PopupError("The task returned an invalid link.") from exc
    if link.scheme != "https" or link.netloc != "github.com":
        raise PopupError("The task returned an unsupported link.")
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    try:
        subprocess.Popen([opener, url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as exc:
        raise PopupError("Could not launch the browser. Use the link above.") from exc


def popup(pane: Pane, category: str | None) -> None:
    command = "status"
    argument = ""
    while command != "quit":
        try:
            if command == "status":
                show_current(pane, category)
            elif command == "list":
                view = argument or "open"
                if view not in VIEWS:
                    raise PopupError("Available views · " + ", ".join(VIEWS))
                rows = task(pane, category, "list", "--view", view)["tasks"]
                for row in rows:
                    show(row, details=view == "blocked")
                if not rows:
                    print("No tasks match this view.")
            elif command == "category" and IDENTIFIER.fullmatch(argument):
                category = argument
                show_current(pane, category)
            elif command == "start":
                title = input("Title · ").strip()
                step = input("First step · ").strip()
                task(pane, category, "start", f"--title={title}", f"--next-step={step}")
                show_current(pane, category)
            elif command == "resume" and TASK_KEY.fullmatch(argument.upper()):
                task(pane, category, "resume", argument.upper())
                show_current(pane, category)
            elif command == "open":
                row = current(pane, category) if not argument else None
                key = row["task_key"] if row else argument.upper()
                if not TASK_KEY.fullmatch(key):
                    raise PopupError("Select a PM task key first.")
                target = task(pane, category, "open", key).get("url")
                if not target:
                    raise PopupError("This task has no board or issue link yet.")
                print(f"{key} · {target}")
                open_link(target)
            elif command:
                print(MENU)
        except PopupError as exc:
            print(exc)
            if exc.code == "category_required":
                print("Choose the personal scope with category NAME.")
        except (EOFError, KeyboardInterrupt):
            return
        try:
            line = input(f"\n{MENU}\n> ").strip().split(maxsplit=1)
        except (EOFError, KeyboardInterrupt):
            return
        command = line[0].lower() if line else ""
        argument = line[1] if len(line) == 2 else ""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pane", default=os.environ.get("HERDR_ACTIVE_PANE_ID"))
    parser.add_argument("--category")
    args = parser.parse_args()
    try:
        if not args.pane or args.pane.startswith("-"):
            raise PopupError("Open PM Flow from a Herdr agent pane.")
        popup(pane_for(args.pane), args.category)
    except PopupError as exc:
        print(exc, file=sys.stderr)
        if sys.stdin.isatty():
            try:
                input("Press Enter to close.")
            except (EOFError, KeyboardInterrupt):
                pass
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
