import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from test_pm import PM, dump, iso, v3_state


def session(started, commits=0, todos=0):
    s = {"focus": "f", "completed_todos": todos, "commits": commits, "decisions": []}
    if started is not None:
        s["started"] = started
    return s


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.projects = self.home / "projects"
        self.projects.mkdir()
        self.now = datetime.now(timezone.utc)

    def project(self, name, current, commits=0):
        d = self.projects / name
        d.mkdir()
        dump(d / ".pm-state.json", v3_state(name, current, commits))
        return d

    def pm(self, *args, expect=0):
        assert str(self.home).startswith(tempfile.gettempdir())
        env = {"HOME": str(self.home), "PATH": os.environ["PATH"]}
        p = subprocess.run([str(PM), *args], env=env, capture_output=True, text=True)
        self.assertEqual(expect, p.returncode, p.stderr)
        return p

    def state(self, d):
        return json.loads((Path(d) / ".pm-state.json").read_text())

    def ago(self, days):
        return iso(self.now - timedelta(days=days))


class TestSessionEndAbandoned(Base):
    def test_history_entry_and_stats(self):
        started = self.ago(30)
        d = self.project("p", session(started, commits=4, todos=2), commits=10)
        before = self.state(d)
        p = self.pm("session-end", str(d), "--abandoned")
        self.assertEqual(f"Session closed as abandoned (started {started})\n", p.stdout)
        after = self.state(d)
        self.assertIsNone(after["current_session"])
        self.assertEqual(
            [{
                "date": started, "focus": "f", "duration_minutes": 0, "commits": 4,
                "completed_todos": 2, "summary": "[abandoned] closed without session-end",
            }],
            after["sessions_history"],
        )
        self.assertEqual(before["stats"]["total_time_minutes"], after["stats"]["total_time_minutes"])
        self.assertEqual(14, after["stats"]["total_commits"])
        self.assertEqual(before["stats"]["last_activity"], after["stats"]["last_activity"])

    def test_missing_counters_count_as_zero(self):
        d = self.project("p", {"started": self.ago(9), "focus": None})
        self.pm("session-end", str(d), "--abandoned")
        entry = self.state(d)["sessions_history"][0]
        self.assertEqual((0, 0), (entry["commits"], entry["completed_todos"]))

    def test_no_active_session_changes_nothing(self):
        d = self.project("p", None)
        before = (d / ".pm-state.json").read_text()
        p = self.pm("session-end", str(d), "--abandoned")
        self.assertEqual("", p.stdout)
        self.assertEqual(before, (d / ".pm-state.json").read_text())

    def test_mutually_exclusive_with_summary_commits_todos(self):
        d = self.project("p", session(self.ago(30)))
        before = (d / ".pm-state.json").read_text()
        for extra in (["--summary", "x"], ["--commits", "1"], ["--todos", "1"]):
            self.pm("session-end", str(d), "--abandoned", *extra, expect=2)
        self.assertEqual(before, (d / ".pm-state.json").read_text())


class TestCloseAbandoned(Base):
    def setUp(self):
        super().setUp()
        self.p2 = self.project("p2", session(self.ago(2)))
        self.p8 = self.project("p8", session(self.ago(8), commits=3))
        self.p40 = self.project("p40", session(self.ago(40)))
        self.none = self.project("none", None)
        self.nostart = self.project("nostart", session(None))
        self.bad = self.project("bad", session("not-a-date"))
        self.migrated = self.project("migrated", session(self.ago(50)))
        (self.migrated / "MIGRATED_TO.md").write_text("moved\n")

    def snapshot(self):
        return {str(p.relative_to(self.home)): p.read_text()
                for p in sorted(self.home.rglob("*")) if p.is_file()}

    def test_closes_only_sessions_older_than_threshold(self):
        p = self.pm("close-abandoned", "--older-than", "7")
        self.assertIsNotNone(self.state(self.p2)["current_session"])
        for d in (self.p8, self.p40):
            st = self.state(d)
            self.assertIsNone(st["current_session"])
            self.assertEqual("[abandoned] closed without session-end", st["sessions_history"][0]["summary"])
        self.assertEqual(3, self.state(self.p8)["stats"]["total_commits"])
        self.assertIsNotNone(self.state(self.migrated)["current_session"])
        self.assertIn(f"{self.p8}  started=", p.stdout)
        self.assertIn("age=8d", p.stdout)
        self.assertIn("age=40d", p.stdout)
        self.assertNotIn(str(self.p2), p.stdout)
        self.assertNotIn(str(self.migrated), p.stdout)
        self.assertIn("Closed 2 sessions. Skipped 2.", p.stdout)

    def test_dry_run_writes_nothing(self):
        before = self.snapshot()
        p = self.pm("close-abandoned", "--older-than", "7", "--dry-run")
        self.assertEqual(before, self.snapshot())
        self.assertIn("age=8d", p.stdout)
        self.assertIn("Would close 2 sessions. Skipped 2.", p.stdout)

    def test_missing_or_unparseable_started_is_skipped_and_not_closed(self):
        p = self.pm("close-abandoned", "--older-than", "0")
        self.assertIn(f"{self.nostart}  skipped: missing started", p.stdout)
        self.assertIn(f"{self.bad}  skipped: unparseable started: not-a-date", p.stdout)
        self.assertIsNotNone(self.state(self.nostart)["current_session"])
        self.assertIsNotNone(self.state(self.bad)["current_session"])
        self.assertEqual([], self.state(self.nostart)["sessions_history"])

    def test_requires_older_than(self):
        self.pm("close-abandoned", expect=2)

    def test_dirs_limits_the_scan(self):
        other = self.home / "other" / "px"
        other.mkdir(parents=True)
        dump(other / ".pm-state.json", v3_state("px", session(self.ago(20))))
        self.pm("close-abandoned", "--older-than", "7", "--dirs", str(self.home / "other"))
        self.assertIsNone(self.state(other)["current_session"])
        self.assertIsNotNone(self.state(self.p8)["current_session"])

COMMITS = [{"sha": "d301c94d", "message": "m1", "repository": "r"}, {"sha": "aa", "message": "m2", "repository": "r"}]
DECISIONS = [{"decision": "use X", "rationale": "because"}]


def list_session(started):
    return {"started": started, "focus": "f", "completed_todos": ["t1", "t2", "t3"],
            "commits": COMMITS, "decisions": DECISIONS}


class TestListShapedCounters(Base):
    def check_entry(self, entry, commits=2):
        self.assertEqual(commits, entry["commits"])
        self.assertEqual(3, entry["completed_todos"])
        self.assertEqual(COMMITS, entry["commit_details"])
        self.assertEqual(DECISIONS, entry["decisions"])

    def test_session_end(self):
        d = self.project("p", list_session(self.ago(1)), commits=10)
        self.pm("session-end", str(d), "--summary", "s")
        st = self.state(d)
        self.check_entry(st["sessions_history"][0])
        self.assertEqual(12, st["stats"]["total_commits"])

    def test_session_end_explicit_commits_keep_details(self):
        d = self.project("p", list_session(self.ago(1)))
        self.pm("session-end", str(d), "--commits", "5")
        entry = self.state(d)["sessions_history"][0]
        self.assertEqual(5, entry["commits"])
        self.assertEqual(COMMITS, entry["commit_details"])

    def test_abandoned(self):
        d = self.project("p", list_session(self.ago(30)), commits=10)
        self.pm("session-end", str(d), "--abandoned")
        st = self.state(d)
        self.check_entry(st["sessions_history"][0])
        self.assertEqual(12, st["stats"]["total_commits"])

    def test_auto_close(self):
        d = self.project("p", list_session(self.ago(1)), commits=10)
        self.pm("session-start", str(d), "--focus", "next")
        st = self.state(d)
        self.check_entry(st["sessions_history"][0])
        self.assertEqual(12, st["stats"]["total_commits"])

    def test_int_session_has_no_extra_keys(self):
        d = self.project("p", session(self.ago(1), commits=2, todos=3))
        self.pm("session-end", str(d))
        entry = self.state(d)["sessions_history"][0]
        self.assertNotIn("commit_details", entry)
        self.assertNotIn("decisions", entry)

    def test_close_abandoned_list_session_and_bad_project_does_not_abort(self):
        good = self.project("good", list_session(self.ago(30)))
        bad = self.project("bad", session(self.ago(30)))
        data = self.state(bad)
        data["stats"]["total_commits"] = "oops"
        dump(bad / ".pm-state.json", data)
        before = (bad / ".pm-state.json").read_text()
        last = self.project("zlast", session(self.ago(30)))
        p = self.pm("close-abandoned", "--older-than", "7")
        self.assertIsNone(self.state(good)["current_session"])
        self.assertIsNone(self.state(last)["current_session"])
        self.assertEqual(before, (bad / ".pm-state.json").read_text())
        self.assertIn(f"{bad}  skipped: TypeError", p.stdout)
        self.assertIn("Closed 2 sessions. Skipped 1.", p.stdout)


if __name__ == "__main__":
    unittest.main()
