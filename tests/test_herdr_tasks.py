import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from adapters.herdr import tasks


def pane(pane_id: str, session: str, cwd: str) -> dict:
    return {"result": {"pane": {
        "pane_id": pane_id,
        "terminal_id": f"terminal-{pane_id}",
        "agent": "opencode",
        "agent_session": {"agent": "opencode", "kind": "id", "source": "herdr:opencode", "value": session},
        "cwd": "/tmp/launcher",
        "foreground_cwd": cwd,
    }}}


class HerdrTasksTests(unittest.TestCase):
    def setUp(self) -> None:
        self.panes = {
            "w1:p1": pane("w1:p1", "ses_first", "/tmp/first"),
            "w1:p2": pane("w1:p2", "ses_second", "/tmp/second"),
        }
        self.bound = {"ses_first": "PM-1", "ses_second": "PM-2"}
        self.tokens = {}

    def herdr(self, noun: str, action: str, pane_id: str, *args: str) -> dict:
        self.assertEqual(noun, "pane")
        if action == "get":
            return deepcopy(self.panes[pane_id])
        self.assertEqual(action, "report-metadata")
        self.assertEqual(args[:2], ("--source", "pm-flow"))
        self.assertEqual(args[2], "--seq")
        self.assertGreater(int(args[3]), 0)
        if args[4] == "--token":
            self.assertEqual(args[-2:], ("--ttl-ms", tasks.TOKEN_TTL_MS))
            name, _, key = args[5].partition("=")
            self.assertEqual(name, "pm_task")
            self.tokens[pane_id] = key
        else:
            self.assertEqual(args[4:], ("--clear-token", "pm_task"))
            self.tokens.pop(pane_id, None)
        return {"result": {}}

    def pm(self, args: list[str], service: str, *, cwd: Path) -> dict:
        self.assertEqual(service, "PM Flow")
        session = args[args.index("--session") + 1]
        self.assertEqual(args[args.index("--execution") + 1], session)
        self.assertEqual(args[args.index("--client") + 1], "opencode")
        self.assertEqual(cwd, Path("/tmp/first" if session == "ses_first" else "/tmp/second"))
        if args[4] == "resume":
            self.assertEqual(args[-2:], ["--category", "personal"])
            self.bound[session] = args[5]
        elif args[4] == "open":
            return {"task_key": args[5], "url": "https://github.com/users/sample/projects/1"}
        else:
            self.assertEqual(args[4], "status")
        key = self.bound.get(session)
        return {"task": {"task_key": key} if key else None}

    def test_two_panes_keep_separate_sessions_and_resume_by_key(self) -> None:
        with patch.object(tasks, "herdr", side_effect=self.herdr), patch.object(tasks, "reply", side_effect=self.pm):
            first = tasks.pane_for("w1:p1")
            second = tasks.pane_for("w1:p2")
            self.assertEqual(tasks.current(first, None)["task_key"], "PM-1")
            self.assertEqual(tasks.current(second, None)["task_key"], "PM-2")
            tasks.task(first, "personal", "resume", "PM-3")
            self.assertEqual(tasks.current(first, "personal")["task_key"], "PM-3")
            self.assertEqual(tasks.task(first, "personal", "open", "PM-3")["task_key"], "PM-3")
        self.assertEqual(self.tokens, {"w1:p1": "PM-3", "w1:p2": "PM-2"})

    def test_session_replaced_during_read_cannot_publish_old_binding(self) -> None:
        def replaced_during_status(args: list[str], service: str, *, cwd: Path) -> dict:
            result = self.pm(args, service, cwd=cwd)
            self.panes["w1:p1"] = pane("w1:p1", "ses_replacement", "/tmp/first")
            return result

        with patch.object(tasks, "herdr", side_effect=self.herdr), patch.object(
            tasks, "reply", side_effect=replaced_during_status,
        ):
            first = tasks.pane_for("w1:p1")
            with self.assertRaisesRegex(tasks.PopupError, "session changed"):
                tasks.current(first, None)
        self.assertEqual(self.tokens, {})

    def test_changed_cwd_prevents_resume_before_cli_call(self) -> None:
        with patch.object(tasks, "herdr", side_effect=self.herdr), patch.object(tasks, "reply") as pm:
            first = tasks.pane_for("w1:p1")
            self.panes["w1:p1"] = pane("w1:p1", "ses_first", "/tmp/outside")
            with self.assertRaisesRegex(tasks.PopupError, "session changed"):
                tasks.task(first, None, "resume", "PM-2")
        pm.assert_not_called()

    def test_missing_foreground_directory_does_not_use_pane_label_directory(self) -> None:
        self.panes["w1:p1"]["result"]["pane"].pop("foreground_cwd")
        with (
            patch.object(tasks, "herdr", side_effect=self.herdr),
            self.assertRaisesRegex(tasks.PopupError, "working directory"),
        ):
            tasks.pane_for("w1:p1")

    def test_unbound_session_clears_only_its_task_token(self) -> None:
        self.tokens.update({"w1:p1": "PM-1", "w1:p2": "PM-2"})
        del self.bound["ses_first"]
        with patch.object(tasks, "herdr", side_effect=self.herdr), patch.object(tasks, "reply", side_effect=self.pm):
            self.assertIsNone(tasks.current(tasks.pane_for("w1:p1"), None))
        self.assertEqual(self.tokens, {"w1:p2": "PM-2"})

    def test_popup_shows_blocker_and_unblock_condition_only_in_blocked_view(self) -> None:
        row = {"task_key": "PM-1", "state": "blocked", "title": "Release",
               "blocker": "Missing fixture", "unblock": "Fixture verified"}
        output = StringIO()
        with (
            patch.object(tasks, "herdr", side_effect=self.herdr),
            patch.object(tasks, "show_current"),
            patch.object(tasks, "task", return_value={"tasks": [row]}),
            patch("builtins.input", side_effect=["list blocked", "list open", "quit"]),
            redirect_stdout(output),
        ):
            tasks.popup(tasks.pane_for("w1:p1"), None)
        self.assertEqual(output.getvalue().count("PM-1  [blocked]  Release"), 2)
        self.assertEqual(output.getvalue().count("Blocked by · Missing fixture"), 1)
        self.assertEqual(output.getvalue().count("Unblock · Fixture verified"), 1)

    def test_herdr_metadata_accepts_its_empty_success_reply(self) -> None:
        result = CompletedProcess([], 0, "", "")
        with patch.object(tasks.subprocess, "run", return_value=result):
            self.assertEqual(tasks.herdr("pane", "report-metadata", "w1:p1"), {})
            with self.assertRaisesRegex(tasks.PopupError, "Could not get a response"):
                tasks.herdr("pane", "get", "w1:p1")

    def test_browser_requires_canonical_github_url(self) -> None:
        with (
            patch.object(tasks.subprocess, "Popen") as launch,
            self.assertRaisesRegex(tasks.PopupError, "unsupported link"),
        ):
            tasks.open_link("https://github.com@other.example")
        launch.assert_not_called()
        with patch.object(tasks.subprocess, "Popen") as launch:
            tasks.open_link("https://github.com/users/sample/projects/1")
            launch.assert_called_once()
