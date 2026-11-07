"""Every path that ends a claim queues it for journaling, and `pm journal owns` reports who logs a session."""
import fcntl
import json
import os
import subprocess
import time
from pathlib import Path

import test_hook

from test_pm import PM

from pmflow import sessions

SCRUB = ("CLAUDE_CODE_SESSION_ID", "CLAUDE_PID")


class EndsBase(test_hook.HookBase):
    def setUp(self):
        super().setUp()
        self.data.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(self.data / "journal.lock", os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)  # a spawned `pm journal run` returns at once; jobs stay inspectable

    def job_files(self, sid):
        queue = self.data / "queue"
        files = sorted(queue.glob("*.json")) if queue.exists() else []
        return [f for f in files if not f.name.endswith(".steps.json")
                and json.loads(f.read_text()).get("session_id") == sid]

    def started(self, sid, cwd, pid=None):
        transcript = self.tmp / f"{sid}.jsonl"
        transcript.write_text("")
        self.hook({"hook_event_name": "SessionStart", "session_id": sid, "cwd": str(cwd),
                   "transcript_path": str(transcript)}, pid=pid)
        return transcript

    def pm(self, *args, sid=None, expect=0):
        env = {k: v for k, v in os.environ.items() if k not in SCRUB}
        if sid:
            env["CLAUDE_CODE_SESSION_ID"] = sid
            env["CLAUDE_PID"] = str(self.pid)
        p = subprocess.run([str(PM), *args], env=env, capture_output=True, text=True, cwd=self.tmp)
        self.assertEqual(expect, p.returncode, p.stderr)
        return p.stdout


class TestSessionEndQueues(EndsBase):
    def test_pm_session_end_then_the_hook_leaves_exactly_one_job(self):
        p = self.project("alpha")
        transcript = self.started("s1", p)
        self.edit("s1", p, p / "a.md")  # binds the session
        out = self.pm("session-end", str(p), "--summary", "wrap", sid="s1")
        self.assertIn("Session ended", out)
        (job,) = [json.loads(f.read_text()) for f in self.job_files("s1")]
        self.assertEqual((str(transcript), str(p), time.strftime("%Y-%m-%d")),
                         (job["transcript_path"], job["bound"], job["day"]))
        self.assertTrue(sessions.is_ended("s1"))

        self.end("s1", p)  # the claim is gone: the hook has nothing more to queue
        self.assertEqual(1, len(self.job_files("s1")))

    def test_a_later_bind_and_session_end_in_the_same_session_update_that_job(self):
        p = self.project("alpha")
        self.started("s1", p)
        self.edit("s1", p, p / "a.md")
        self.pm("session-end", str(p), sid="s1")
        (first,) = self.job_files("s1")

        self.started("s1", p)  # the Claude session carries on: a new claim, a new bind
        self.edit("s1", p, p / "b.md")
        self.end("s1", p)
        (second,) = self.job_files("s1")
        self.assertEqual(first, second)  # updated in place, not a second job

    def test_session_end_that_only_detaches_still_queues_the_session(self):
        p = self.project("alpha")
        pid_a, pid_b = self.fake_claude(), self.fake_claude()
        self.started("a", p, pid=pid_a)
        self.edit("a", p, p / "a.md")
        self.started("b", p, pid=pid_b)
        self.hook({"hook_event_name": "PostToolUse", "session_id": "b", "cwd": str(p), "tool_name": "Write",
                   "tool_input": {"file_path": str(p / "b.md")}}, pid=pid_b)
        out = self.pm("session-end", str(p), sid="b")
        self.assertIn("Detached; 1 session(s) still attached", out)
        self.assertEqual(1, len(self.job_files("b")))
        self.assertEqual(0, len(self.job_files("a")))  # still running

    def test_detach_reports_the_ended_claim_and_stays_silent_when_unbound(self):
        p = self.project("alpha")
        sessions.claim("s1", self.pid, "/x", "/t.jsonl")
        seen = []
        self.assertEqual("unbound", sessions.detach("s1", on_ended=seen.append))
        self.assertEqual([], seen)
        sessions.bind("s1", p, "f")
        self.assertEqual("closed", sessions.detach("s1", on_ended=seen.append))
        (claim,) = seen
        self.assertEqual(("s1", str(p), "/t.jsonl"), (claim["session_id"], claim["bound"], claim["transcript_path"]))
        self.assertIn("ended_at", claim)

    def test_a_failing_callback_never_breaks_detach(self):
        p = self.project("alpha")
        sessions.claim("s1", self.pid, "/x", "/t.jsonl")
        sessions.bind("s1", p, "f")

        def boom(claim):
            raise RuntimeError("queue full")

        self.assertEqual("closed", sessions.detach("s1", on_ended=boom))
        last = json.loads((self.data / "errors.jsonl").read_text().splitlines()[-1])
        self.assertEqual("detach.on_ended", last["where"])

    def test_pm_sweep_queues_what_it_ends_and_a_dry_run_does_not(self):
        p = self.project("alpha")
        transcript = self.tmp / "dead.jsonl"
        transcript.write_text("")
        sessions.claim("dead", self.dead_pid(), "/x", str(transcript))
        sessions.bind("dead", p, "f")
        self.assertIn("Would sweep 1", self.pm("sweep", "--dry-run"))
        self.assertEqual([], self.job_files("dead"))
        self.assertFalse(sessions.is_ended("dead"))

        self.assertIn("Swept 1", self.pm("sweep"))
        (job,) = [json.loads(f.read_text()) for f in self.job_files("dead")]
        self.assertEqual((str(transcript), str(p)), (job["transcript_path"], job["bound"]))
        self.assertTrue(sessions.is_ended("dead"))

    def test_other_claim_ending_paths(self):
        """Audit: sweep and bind queue through their callbacks (covered in test_journal); the abandoned
        commands end no claim, and a rebind keeps the claim alive."""
        p, q = self.project("alpha"), self.project("beta")
        sessions.claim("s1", self.pid, "/x", "/t.jsonl")
        sessions.bind("s1", p, "f")
        seen = []
        sessions.bind("s1", q, "g", on_ended=seen.append)  # rebind: the claim lives on, nothing is ended
        self.assertEqual([], seen)
        self.assertIsNotNone(sessions.get_claim("s1"))
        self.assertEqual(str(q), sessions.get_claim("s1")["bound"])


class TestOwns(EndsBase):
    def owns(self, project, sid="s1", expect=0):
        out = self.pm("journal", "owns", str(project), sid=sid, expect=expect)
        self.assertEqual(1, len(out.strip().splitlines()))
        return out.strip()

    def test_exit_2_when_the_session_id_is_unknown(self):
        p = self.project("alpha")
        self.assertIn("CLAUDE_CODE_SESSION_ID is not set", self.pm("journal", "owns", str(p), expect=2))

    def test_exit_0_for_a_bound_session_live_or_ended(self):
        p = self.project("alpha")
        self.started("s1", p)
        self.edit("s1", p, p / "a.md")
        self.assertIn("owned: the journaler logs this session", self.owns(p))
        self.pm("session-end", str(p), sid="s1")
        self.assertTrue(sessions.is_ended("s1"))
        self.assertIn("owned", self.owns(p))  # the claim now lives in claims/done

    def test_paths_are_compared_by_realpath(self):
        p = self.project("alpha")
        link = self.tmp / "link-to-alpha"
        link.symlink_to(p)
        self.started("s1", p)
        self.edit("s1", p, p / "a.md")
        self.owns(link)

    def test_exit_1_for_every_other_case(self):
        p, q = self.project("alpha"), self.project("beta")
        self.assertIn("no claim", self.owns(p, expect=1))

        self.started("s1", self.tmp)  # a claim with no project
        self.assertIn("not bound", self.owns(p, expect=1))

        sessions.set_candidate("s1", __import__("pmflow.resolve", fromlist=["Resolution"]).Resolution(p, "r", [], None))
        self.assertIn("only a candidate", self.owns(p, expect=1))

        self.started("s2", p)
        self.edit("s2", p, p / "a.md")
        self.assertIn("bound to another project", self.owns(q, sid="s2", expect=1))

    def test_exit_1_without_a_transcript_or_in_an_oncall_project(self):
        p = self.project("alpha")
        sessions.claim("s3", self.pid, "/x", None)
        sessions.bind("s3", p, "f")
        self.assertIn("no transcript", self.owns(p, sid="s3", expect=1))

        incident = self.project("inc", parent=self.root / "oncall")
        sessions.claim("s4", self.pid, "/x", "/t.jsonl")
        sessions.bind("s4", incident, "f")
        self.assertIn("never journaled", self.owns(incident, sid="s4", expect=1))

    def test_exit_1_when_the_worker_would_skip_the_project_or_the_transcript(self):
        p = self.project("alpha")
        transcript = self.started("s1", p)
        self.edit("s1", p, p / "a.md")
        self.assertIn("owned:", self.owns(p))

        transcript.unlink()
        self.assertIn("transcript file does not exist", self.owns(p, expect=1))
        transcript.write_text("")
        self.assertIn("owned:", self.owns(p))

        (p / ".pm-state.json").unlink()
        self.assertIn("no .pm-state.json", self.owns(p, expect=1))

    def test_it_is_read_only(self):
        p = self.project("alpha")
        self.started("s1", p)
        self.edit("s1", p, p / "a.md")
        before = (self.data / "claims" / "s1.json").read_text()
        self.owns(p)
        self.owns(self.project("beta"), expect=1)
        self.assertEqual(before, (self.data / "claims" / "s1.json").read_text())
        self.assertFalse((self.data / "queue").exists())
        # an unknown session creates nothing either
        self.owns(p, sid="nobody", expect=1)
        self.assertFalse((self.data / "claims" / "nobody.json").exists())
        self.assertFalse((self.data / "queue").exists())
