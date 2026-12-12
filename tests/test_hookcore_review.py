"""Regression tests for the adversarial-review fixes (sweep isolation, claims, lifecycle, events,
resolve, digest, permissions, lock, housekeeping)."""

import fcntl
import json
import os
import stat
import subprocess
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from test_hookcore import Base, SCRUBBED
from test_pm import PM, dump, iso

from pmflow import digest, errors, events, gitutil, lifecycle, resolve, sessions, state


def ago(**kw):
    return iso(datetime.now(timezone.utc) - timedelta(**kw))


def error_lines(base):
    path = base.data / "errors.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


class TestSweepIsolation(Base):
    def bound_dead(self, name, sid):
        proj = self.project(name)
        self.new_claim(sid, self.dead_pid())
        sessions.bind(sid, proj, "f")
        return proj

    def test_corrupt_project_does_not_block_other_claims_or_repeat(self):
        bad = self.bound_dead("bad", "s-bad")
        good = self.bound_dead("good", "s-good")
        (bad / ".pm-state.json").write_text("{corrupt")
        self.assertEqual(["good"], sessions.sweep())
        self.assertIsNone(self.read(good)["current_session"])
        self.assertEqual([], sessions.claims_list())  # the bad claim is ended, not retried forever
        recorded = error_lines(self)
        self.assertEqual("detach", recorded[0]["where"])
        self.assertIn("s-bad", recorded[0]["context"])
        self.assertIn(str(bad), recorded[0]["context"])
        self.assertEqual([], sessions.sweep())  # nothing left to fail again

    def test_started_null_closes_with_zero_duration(self):
        proj = self.bound_dead("p", "s1")
        data = self.read(proj)
        data["current_session"]["started"] = None
        dump(proj / ".pm-state.json", data)
        self.assertEqual(["p"], sessions.sweep())
        entry = self.read(proj)["sessions_history"][0]
        self.assertEqual(0, entry["duration_minutes"])

    def test_unexpected_error_per_claim_is_recorded_and_the_rest_continue(self):
        a = self.bound_dead("a", "s-a")
        b = self.bound_dead("b", "s-b")
        real = sessions._detach_locked

        def flaky(session_id, *args, **kw):
            if session_id == "s-a":
                raise RuntimeError("boom")
            return real(session_id, *args, **kw)

        with mock.patch.object(sessions, "_detach_locked", flaky):
            self.assertEqual(["b"], sessions.sweep())
        self.assertIsNone(self.read(b)["current_session"])
        self.assertIsNotNone(self.read(a)["current_session"])
        self.assertIn("claim=s-a", error_lines(self)[0]["context"])
        self.assertEqual("sweep", error_lines(self)[0]["where"])

    def test_record_accepts_context(self):
        errors.record("w", ValueError("x"), context="claim=1")
        errors.record("w", ValueError("x"))
        first, second = error_lines(self)
        self.assertEqual("claim=1", first["context"])
        self.assertNotIn("context", second)


class TestClaims(Base):
    def test_none_never_overwrites_stored_fields(self):
        pid = self.fake_claude()
        sessions.claim("s1", pid, "/work", "/t.jsonl")
        c = sessions.claim("s1", None, None, None)
        self.assertEqual((pid, "/work", "/t.jsonl"), (c["claude_pid"], c["cwd"], c["transcript_path"]))
        self.assertIsNotNone(c["claude_pid_start"])

    def test_pid_start_is_recorded_and_checked(self):
        pid = self.fake_claude()
        c = sessions.claim("s1", pid, "/x", None)
        stat_text = Path(f"/proc/{pid}/stat").read_text()
        self.assertEqual(stat_text[stat_text.rindex(")") + 2:].split()[19], c["claude_pid_start"])
        self.assertTrue(sessions.alive(pid, c["claude_pid_start"]))
        self.assertFalse(sessions.alive(pid, "1"))  # same pid, different process: pid reuse

    def test_touch_updates_last_seen_only_for_existing_claims(self):
        sessions.claim("s1", None, "/x", None)
        path = self.data / "claims" / "s1.json"
        data = json.loads(path.read_text())
        data["last_seen"] = "2020-01-01T00:00:00Z"
        dump(path, data)
        sessions.touch("s1")
        self.assertGreater(sessions.get_claim("s1")["last_seen"], "2020-01-01T00:00:00Z")
        sessions.touch("nope")
        self.assertIsNone(sessions.get_claim("nope"))

    def test_claim_without_pid_dies_after_24h_unseen(self):
        stale, fresh = self.project("stale"), self.project("fresh")
        for sid, proj in (("stale", stale), ("fresh", fresh)):
            sessions.claim(sid, None, "/x", None)
            sessions.bind(sid, proj, "f")
        path = self.data / "claims" / "stale.json"
        data = json.loads(path.read_text())
        data["last_seen"] = ago(hours=25)
        dump(path, data)
        self.assertTrue(sessions.claim_alive(sessions.get_claim("fresh")))
        self.assertFalse(sessions.claim_alive(sessions.get_claim("stale")))
        self.assertEqual(["stale"], sessions.sweep())
        self.assertIsNotNone(self.read(fresh)["current_session"])

    def test_is_ended(self):
        proj = self.project("p")
        self.assertFalse(sessions.is_ended("s1"))
        sessions.claim("s1", self.fake_claude(), "/x", None)
        sessions.bind("s1", proj, "f")
        self.assertFalse(sessions.is_ended("s1"))
        sessions.detach("s1")
        self.assertTrue(sessions.is_ended("s1"))
        sessions.claim("s1", self.fake_claude(), "/x", None)  # the session resumed
        self.assertFalse(sessions.is_ended("s1"))

    def test_pid_from_env(self):
        for raw, expected in (("1234", 1234), ("1", None), ("0", None), ("abc", None), ("", None)):
            with mock.patch.dict(os.environ, {"CLAUDE_PID": raw}):
                self.assertEqual(expected, sessions.pid_from_env(), raw)
        os.environ.pop("CLAUDE_PID", None)
        self.assertIsNone(sessions.pid_from_env())

    def test_set_pr_with_null_links(self):
        proj = self.project("p")
        sessions.claim("s1", self.fake_claude(), "/x", None)
        sessions.bind("s1", proj, "f")
        data = self.read(proj)
        data["links"] = None
        dump(proj / ".pm-state.json", data)
        sessions.set_pr("s1", "https://github.com/o/r/pull/1")
        self.assertEqual("https://github.com/o/r/pull/1", self.read(proj)["links"]["pr"])


class TestBindResults(Base):
    def test_reopened_when_the_session_was_closed_under_the_claim(self):
        proj = self.project("p")
        sessions.claim("s1", self.fake_claude(), "/x", None)
        self.assertEqual("opened", sessions.bind("s1", proj, "f"))
        data = self.read(proj)
        data["current_session"] = None
        dump(proj / ".pm-state.json", data)
        self.assertEqual("reopened", sessions.bind("s1", proj, "g"))
        self.assertEqual("g", self.read(proj)["current_session"]["focus"])


class TestLifecycle(Base):
    def open_data(self, started, commits=0):
        return {"current_session": {"started": started, "focus": "f", "commits": commits,
                                    "completed_todos": 0, "decisions": []},
                "stats": {"last_activity": "2020-01-01T00:00:00Z"}}

    def test_duration_and_last_activity_follow_ended_at(self):
        data = self.open_data("2026-01-01T10:00:00Z")
        duration, _, _ = lifecycle.close_session(data, "s", ended_at="2026-01-01T11:30:00Z")
        self.assertEqual(90, duration)
        self.assertEqual("2026-01-01T11:30:00Z", data["stats"]["last_activity"])
        self.assertEqual(90, data["stats"]["total_time_minutes"])

    def test_long_auto_close_keeps_elapsed_time_separate_from_work_time(self):
        data = self.open_data("2026-01-01T10:00:00Z", commits=2)
        data["stats"]["total_time_minutes"] = 20
        data["sessions_history"] = [{"duration_minutes": 20}]
        lifecycle.auto_close(data, ended_at="2026-01-04T10:00:00Z")
        first, inferred = data["sessions_history"]
        self.assertEqual({"duration_minutes": 20}, first)
        self.assertEqual(0, inferred["duration_minutes"])
        self.assertEqual(4320, inferred["inferred_elapsed_minutes"])
        self.assertEqual(20, data["stats"]["total_time_minutes"])
        self.assertEqual(2, data["stats"]["total_commits"])

    def test_explicit_long_close_and_exactly_one_day_auto_close_still_count(self):
        data = self.open_data("2026-01-01T10:00:00Z")
        lifecycle.close_session(data, "[swept] user summary", ended_at="2026-01-03T10:00:00Z")
        self.assertEqual(2880, data["stats"]["total_time_minutes"])
        self.assertNotIn("inferred_elapsed_minutes", data["sessions_history"][0])
        data = self.open_data("2026-01-01T10:00:00Z")
        lifecycle.auto_close(data, ended_at="2026-01-02T10:00:00Z")
        self.assertEqual(1440, data["stats"]["total_time_minutes"])

    def test_long_sweep_keeps_last_seen_without_counting_idle_days(self):
        proj = self.project("p")
        sessions.claim("s1", self.dead_pid(), "/x", None)
        sessions.bind("s1", proj, "f")
        data = self.read(proj)
        data["current_session"]["started"] = "2026-01-01T10:00:00Z"
        dump(proj / ".pm-state.json", data)
        path = self.data / "claims" / "s1.json"
        claim = json.loads(path.read_text())
        claim["last_seen"] = "2026-01-03T10:00:00Z"
        dump(path, claim)
        self.assertEqual(["p"], sessions.sweep())
        after = self.read(proj)
        self.assertEqual(claim["last_seen"], after["stats"]["last_activity"])
        self.assertEqual(data["stats"]["total_time_minutes"], after["stats"]["total_time_minutes"])
        self.assertEqual(2880, after["sessions_history"][0]["inferred_elapsed_minutes"])
        self.assertEqual(0, after["sessions_history"][0]["duration_minutes"])

    def test_abandoned_counts_no_time_and_keeps_last_activity(self):
        data = self.open_data("2020-01-01T10:00:00Z", commits=3)
        lifecycle.close_session(data, "[abandoned]", abandoned=True)
        self.assertEqual(0, data["sessions_history"][0]["duration_minutes"])
        self.assertEqual("2020-01-01T00:00:00Z", data["stats"]["last_activity"])
        self.assertEqual(3, data["stats"]["total_commits"])

    def test_started_null_or_missing(self):
        for started in (None, "garbage"):
            data = self.open_data(started)
            lifecycle.close_session(data, "s", ended_at="2026-01-01T11:00:00Z")
            self.assertEqual(0, data["sessions_history"][0]["duration_minutes"])

    def test_sweep_end_is_last_seen_or_transcript_mtime(self):
        proj = self.project("p")
        transcript = self.tmp / "t.jsonl"
        transcript.write_text("x\n")
        sessions.claim("s1", self.dead_pid(), "/x", str(transcript))
        sessions.bind("s1", proj, "f")
        data = self.read(proj)
        data["current_session"]["started"] = ago(hours=5)
        dump(proj / ".pm-state.json", data)
        path = self.data / "claims" / "s1.json"
        claim = json.loads(path.read_text())
        claim["last_seen"] = ago(hours=4)
        dump(path, claim)
        mtime = time.time() - 3 * 3600
        os.utime(transcript, (mtime, mtime))
        sessions.sweep()
        entry = self.read(proj)["sessions_history"][0]
        self.assertIn(entry["duration_minutes"], (119, 120))  # 5h start, last sign of life 3h ago
        end = datetime.fromtimestamp(mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertEqual(end, self.read(proj)["stats"]["last_activity"])

    def test_sweep_end_falls_back_to_claim_start(self):
        proj = self.project("p")
        sessions.claim("s1", self.dead_pid(), "/x", None)
        sessions.bind("s1", proj, "f")
        data = self.read(proj)
        data["current_session"]["started"] = ago(hours=3)
        dump(proj / ".pm-state.json", data)
        path = self.data / "claims" / "s1.json"
        claim = json.loads(path.read_text())
        claim.pop("last_seen")
        claim["started_at"] = ago(hours=2)
        dump(path, claim)
        sessions.sweep()
        self.assertIn(self.read(proj)["sessions_history"][0]["duration_minutes"], (59, 60))


class TestEventsReview(Base):
    def kinds(self, cmd, cwd="/work/repo"):
        return [(e.kind, e.repo_dir) for e in events.parse_bash(cmd, cwd)]

    def test_opens(self):
        self.assertTrue(all(events.opens(k) for k in ("commit", "push", "pr_create")))
        self.assertFalse(events.opens("pr_merge"))

    def test_dash_c_expands_home_and_variables(self):
        with mock.patch.dict(os.environ, {"HOME": "/home/u", "REPO": "/srv/r"}):
            self.assertEqual([("commit", "/home/u/x")], self.kinds("git -C ~/x commit -m m"))
            self.assertEqual([("commit", "/srv/r/sub")], self.kinds("git -C $REPO/sub commit -m m"))

    def test_wrapper_words_are_skipped(self):
        for cmd in ("env git commit -m x", "time git commit -m x", "env A=1 git commit -m x",
                    "if true; then git commit -m x; fi", "for i in 1; do git commit -m x; done",
                    "rtk git commit -m x", "A=1 rtk git commit -m x"):
            self.assertEqual([("commit", "/work/repo")], self.kinds(cmd), cmd)
        self.assertEqual([("pr_create", "/work/repo")], self.kinds("rtk gh pr create --draft"))

    def test_pr_url_from(self):
        out = "see https://github.com/a/b/pull/1 and then\nhttps://github.com/o/r/pull/12\n"
        self.assertEqual("https://github.com/o/r/pull/12", events.pr_url_from(out))
        self.assertEqual("https://github.com/a/b/pull/1", events.pr_url_from(out, "A/B"))
        self.assertEqual("https://github.com/o/r/pull/12", events.pr_url_from(out, "x/y"))
        self.assertIsNone(events.pr_url_from("https://github.com/o%20x/r/pull/1"))

    def test_repo_on_another_projects_ticket_branch_does_not_match(self):
        a = self.project("a", ticket="100001")
        b = self.project("b", ticket="111111")
        repo = self.repo("repo", branch="sc-100001/x")
        claim = {"repo_root": str(repo)}
        ev = events.Event("commit", str(repo))
        self.assertTrue(events.event_matches(ev, claim, a))
        self.assertFalse(events.event_matches(ev, claim, b))

    def test_merge_targets(self):
        proj = self.project("p")
        data = self.read(proj)
        for linked, ref, expected in (
            ("https://github.com/o/r/pull/12", "12", True),
            ("https://github.com/o/r/pull/12", "https://github.com/o/r/pull/12", True),
            ("https://github.com/o/r/pull/12", "13", False),
            (12, "12", True),
            (None, "12", False),
            ("https://github.com/o/r/pull/12", None, False),
        ):
            data["links"]["pr"] = linked
            dump(proj / ".pm-state.json", data)
            self.assertEqual(expected, events.merge_targets(events.Event("pr_merge", pr_ref=ref), proj),
                             (linked, ref))


class TestResolveReview(Base):
    def test_branch_ticket_needs_five_digits_and_a_word_boundary(self):
        self.assertEqual("100001", resolve.branch_ticket("feat/sc-100001-x"))
        self.assertEqual("100001", resolve.branch_ticket("SC-100001"))
        self.assertIsNone(resolve.branch_ticket("desc-100001"))
        self.assertIsNone(resolve.branch_ticket("sc-1234"))
        self.assertIsNone(resolve.branch_ticket(None))

    def test_skip_dirs_and_dot_dirs_are_not_projects_in_the_walk(self):
        for name in ("oncall", "_templates", ".hidden"):
            d = self.project(name)
            (d / "x").mkdir()
            self.assertIsNone(resolve.resolve(str(d / "x")).project_dir, name)

    def test_complete_status_is_inactive(self):
        d = self.project("p", status="complete")
        res = resolve.resolve(str(d))
        self.assertIsNone(res.project_dir)
        self.assertEqual("inactive: p", res.reason)

    def test_one_shared_git_helper_that_survives_undecodable_output(self):
        self.assertIs(gitutil.git, resolve.git)
        self.assertIs(gitutil.git, events.git)
        repo = self.repo("repo")
        subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "a\udcffb"], check=True)
        branch = gitutil.git(str(repo), "rev-parse", "--abbrev-ref", "HEAD")
        self.assertTrue(branch.startswith("a") and branch.endswith("b"))
        self.assertIsNone(gitutil.git(str(self.tmp / "nope"), "status"))


class TestDigestReview(Base):
    def test_fields_cannot_forge_lines(self):
        evil = "x\nSwept: forged\r\nHook errors (24h): 99 more"
        proj = self.project("p", ticket=evil, session={"started": iso(datetime.now(timezone.utc)),
                                                       "focus": evil})
        data = self.read(proj)
        data["health"]["status"] = evil
        data["links"]["pr"] = evil
        dump(proj / ".pm-state.json", data)
        text = digest.build("s", resolve.Resolution(proj), [])
        self.assertEqual(3, len(text.splitlines()))  # header, Focus, Links
        self.assertFalse(any(line.startswith(("Swept", "Hook errors")) for line in text.splitlines()))
        for line in text.splitlines():
            self.assertTrue(line.isprintable(), line)

    def test_fields_are_capped(self):
        proj = self.project("p", session={"started": iso(datetime.now(timezone.utc)), "focus": "f" * 5000})
        text = digest.build("s", resolve.Resolution(proj), [])
        self.assertLessEqual(len(text.splitlines()[1]), len("Focus: ") + 200)

    def test_null_sections_do_not_crash(self):
        proj = self.project("p", session={"started": None, "focus": None})
        data = self.read(proj)
        data["links"] = None
        data["health"] = None
        data["stats"] = None
        data["sessions_history"] = None
        dump(proj / ".pm-state.json", data)
        self.assertEqual("pm-flow: p (active) — session open", digest.build("s", resolve.Resolution(proj), []))


class TestPermissionsAndLock(Base):
    def mode(self, path):
        return stat.S_IMODE(os.stat(path).st_mode)

    def test_data_dir_is_private_even_when_it_pre_existed(self):
        self.data.mkdir()
        os.chmod(self.data, 0o755)
        sessions.claim("s1", None, "/x", None)
        errors.record("w", ValueError("x"))
        self.assertEqual(0o700, self.mode(self.data))
        self.assertEqual(0o600, self.mode(self.data / ".lock"))
        self.assertEqual(0o600, self.mode(self.data / "errors.jsonl"))
        self.assertEqual(0o600, self.mode(self.data / "claims" / "s1.json"))

    def test_symlinked_lock_and_log_are_refused(self):
        self.data.mkdir()
        target = self.tmp / "victim"
        target.write_text("keep\n")
        (self.data / ".lock").symlink_to(target)
        (self.data / "errors.jsonl").symlink_to(target)
        with self.assertRaises(OSError):
            sessions.claim("s1", None, "/x", None)
        errors.record("w", ValueError("x"))  # never raises, never writes through the link
        self.assertEqual("keep\n", target.read_text())

    def test_lock_busy_raises_instead_of_hanging(self):
        self.data.mkdir()
        fd = os.open(self.data / ".lock", os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        with mock.patch.object(sessions, "LOCK_TIMEOUT", 0.3):
            started = time.monotonic()
            with self.assertRaises(sessions.LockBusy):
                sessions.claim("s1", None, "/x", None)
            self.assertLess(time.monotonic() - started, 2)


class TestHousekeeping(Base):
    def test_old_done_claims_are_deleted_and_recent_kept(self):
        proj = self.project("p")
        for sid in ("old", "new"):
            sessions.claim(sid, self.fake_claude(), "/x", None)
            sessions.bind(sid, proj, "f")
            sessions.detach(sid)
        old = self.data / "claims" / "done" / "old.json"
        past = time.time() - 31 * 86400
        os.utime(old, (past, past))
        sessions.sweep()
        self.assertFalse(old.exists())
        self.assertTrue((self.data / "claims" / "done" / "new.json").exists())

    def test_error_log_is_trimmed_by_sweep(self):
        self.data.mkdir()
        log = self.data / "errors.jsonl"
        rows = [json.dumps({"t": ago(minutes=1), "where": "w", "type": "E", "msg": str(i)}) for i in range(1100)]
        log.write_text("\n".join(rows) + "\n")
        sessions.sweep()
        lines = log.read_text().splitlines()
        self.assertEqual(500, len(lines))
        self.assertEqual("1099", json.loads(lines[-1])["msg"])

    def test_count_since_reads_only_the_kept_tail(self):
        self.data.mkdir()
        recent = [json.dumps({"t": ago(minutes=1), "where": "w", "type": "E", "msg": "r"}) for _ in range(200)]
        old = [json.dumps({"t": "2020-01-01T00:00:00Z", "where": "w", "type": "E", "msg": "o"}) for _ in range(500)]
        (self.data / "errors.jsonl").write_text("\n".join(recent + old) + "\n")
        self.assertEqual(0, errors.count_since(24))


class TestCliReview(Base):
    def pm(self, *args, sid=None, pid=None, expect=0):
        env = {k: v for k, v in os.environ.items() if k not in SCRUBBED}
        if sid:
            env["CLAUDE_CODE_SESSION_ID"] = sid
        if pid:
            env["CLAUDE_PID"] = str(pid)
        p = subprocess.run([str(PM), *args], env=env, capture_output=True, text=True, cwd=self.tmp)
        self.assertEqual(expect, p.returncode, p.stderr)
        return p.stdout

    def attach_live_owner(self, proj):
        sessions.claim("owner", self.fake_claude(), "/x", None)
        sessions.bind("owner", proj, "owner focus")

    def test_session_end_from_an_unbound_session_does_not_close_live_sessions(self):
        proj = self.project("p")
        self.attach_live_owner(proj)
        out = self.pm("session-end", str(proj), "--summary", "x", sid="stranger")
        self.assertEqual("Not closed: 1 live Claude session(s) attached\n", out)
        self.assertIsNotNone(self.read(proj)["current_session"])
        self.assertEqual([], self.read(proj)["sessions_history"])

    def test_abandoned_skips_projects_with_live_sessions(self):
        proj = self.project("p")
        self.attach_live_owner(proj)
        data = self.read(proj)
        data["current_session"]["started"] = ago(days=30)
        dump(proj / ".pm-state.json", data)
        self.assertEqual("Skipped: 1 live Claude session(s) attached\n",
                         self.pm("session-end", str(proj), "--abandoned"))
        self.assertIsNotNone(self.read(proj)["current_session"])
        dry = self.pm("close-abandoned", "--older-than", "7", "--dry-run", "--dirs", str(self.root))
        self.assertIn(f"{proj}  skipped: 1 live Claude session(s) attached", dry)
        out = self.pm("close-abandoned", "--older-than", "7", "--dirs", str(self.root))
        self.assertIn("skipped: 1 live Claude session(s) attached", out)
        self.assertIn("Closed 0 sessions. Skipped 1.", out)
        self.assertIsNotNone(self.read(proj)["current_session"])

    def test_detach_only_says_the_summary_was_not_recorded(self):
        proj = self.project("p")
        self.attach_live_owner(proj)
        pid = self.fake_claude()
        self.pm("session-start", str(proj), "--focus", "joiner", sid="joiner", pid=pid)
        out = self.pm("session-end", str(proj), "--summary", "my notes", sid="joiner")
        self.assertEqual("Detached; 1 session(s) still attached\n"
                         "Summary not recorded: 1 session(s) still attached\n", out)
        self.pm("session-start", str(proj), "--focus", "again", sid="joiner", pid=pid)
        self.assertEqual("Detached; 1 session(s) still attached\n", self.pm("session-end", str(proj), sid="joiner"))


class TestVerifierFollowUps(Base):
    def test_non_int_pid_is_dead_and_does_not_abort_sweep_or_claims(self):
        good = self.project("good")
        sessions.claim("s-good", self.dead_pid(), "/x", None)
        sessions.bind("s-good", good, "f")
        for bad in ("abc", True, -5, 1.5, [1]):
            self.assertFalse(sessions.alive(bad), bad)
        weird = self.project("weird")
        sessions.claim("s-weird", self.fake_claude(), "/x", None)
        sessions.bind("s-weird", weird, "f")
        path = self.data / "claims" / "s-weird.json"
        data = json.loads(path.read_text())
        data["claude_pid"] = "not-a-pid"
        dump(path, data)
        env = {k: v for k, v in os.environ.items() if k not in SCRUBBED}
        out = subprocess.run([str(PM), "claims"], env=env, capture_output=True, text=True, check=True)
        self.assertIn("alive=False", out.stdout)
        self.assertEqual(["good", "weird"], sorted(sessions.sweep()))
        self.assertEqual([], sessions.claims_list())

    def test_orphan_auto_close_ends_at_the_dead_claims_last_sign_of_life(self):
        proj = self.project("p")
        sessions.claim("old", self.dead_pid(), "/x", None)
        sessions.bind("old", proj, "first")
        data = self.read(proj)
        data["current_session"]["started"] = ago(hours=50)
        dump(proj / ".pm-state.json", data)
        path = self.data / "claims" / "old.json"
        claim = json.loads(path.read_text())
        claim["last_seen"] = ago(hours=48)
        dump(path, claim)
        sessions.claim("new", self.fake_claude(), "/x", None)
        self.assertEqual("opened", sessions.bind("new", proj, "second"))
        entry = self.read(proj)["sessions_history"][0]
        self.assertIn(entry["duration_minutes"], (119, 120))  # not 50 hours
        self.assertEqual(["new"], sessions.attached(proj))
        self.assertTrue((self.data / "claims" / "done" / "old.json").exists())
        self.assertEqual([], sessions.sweep())  # nothing left to sweep again
        self.assertEqual(1, len(self.read(proj)["sessions_history"]))

    def test_orphan_without_claims_closes_at_now(self):
        proj = self.project("p", session={"started": ago(minutes=30), "focus": "f", "commits": 0,
                                           "completed_todos": 0, "decisions": []})
        sessions.claim("s1", self.fake_claude(), "/x", None)
        sessions.bind("s1", proj, "g")
        self.assertIn(self.read(proj)["sessions_history"][0]["duration_minutes"], (29, 30))

    def test_project_state_lock_is_bounded(self):
        proj = self.project("p")
        fd = os.open(proj, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        with mock.patch.object(state, "LOCK_TIMEOUT", 0.3):
            started = time.monotonic()
            with self.assertRaises(state.LockBusy):
                with state.update(proj):
                    pass
            self.assertLess(time.monotonic() - started, 2)
        self.assertIs(sessions.LockBusy, state.LockBusy)

    def test_close_never_predates_start(self):
        data = {"current_session": {"started": "2026-01-02T10:00:00Z", "focus": "f", "commits": 0,
                                    "completed_todos": 0, "decisions": []},
                "stats": {}}
        duration, _, _ = lifecycle.close_session(data, "s", ended_at="2026-01-01T10:00:00Z")
        self.assertEqual(0, duration)
        self.assertEqual("2026-01-02T10:00:00Z", data["stats"]["last_activity"])
        self.assertEqual(0, data["stats"]["total_time_minutes"])


if __name__ == "__main__":
    unittest.main()
