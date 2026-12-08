"""Contract tests for bin/pm-hook: stdin JSON per event in, stdout JSON and side effects out."""
import fcntl
import json
import os
import subprocess
import time
import unittest
from pathlib import Path

from test_hookcore import Base

from pmflow import sessions

HOOK = Path(__file__).resolve().parent.parent / "bin" / "pm-hook"


class HookBase(Base):
    def setUp(self):
        super().setUp()
        self.pid = self.fake_claude()

    def hook(self, payload, pid=None, extra_env=None):
        # The journal worker the hook spawns must never reach a real model from a test, and an
        # ambient capture directory must not record this suite's fixtures.
        env = {key: value for key, value in os.environ.items() if key != "PM_HOOK_CAPTURE_DIR"}
        env.update(CLAUDE_PID=str(pid or self.pid), PM_FLOW_CLAUDE="/bin/false", **(extra_env or {}))
        start = time.monotonic()
        out = subprocess.run([str(HOOK)], input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=30)
        self.elapsed = time.monotonic() - start
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout

    def start(self, sid, cwd, source="startup", pid=None):
        return self.hook({"hook_event_name": "SessionStart", "session_id": sid, "cwd": str(cwd), "source": source}, pid)

    def bash(self, sid, cwd, command, stdout=""):
        return self.hook({
            "hook_event_name": "PostToolUse", "session_id": sid, "cwd": str(cwd), "tool_name": "Bash",
            "tool_input": {"command": command}, "tool_response": {"stdout": stdout, "stderr": ""},
        })

    def edit(self, sid, cwd, path):
        return self.hook({
            "hook_event_name": "PostToolUse", "session_id": sid, "cwd": str(cwd), "tool_name": "Write",
            "tool_input": {"file_path": str(path)},
        })

    def end(self, sid, cwd):
        return self.hook({"hook_event_name": "SessionEnd", "session_id": sid, "cwd": str(cwd), "reason": "other"})

    def kill(self, pid):
        for p in self.procs:
            if p.pid == pid:
                p.kill()
                p.wait()

    def bound_then_dead(self, sid, project):
        """A session that bound to the project and then died without SessionEnd."""
        pid = self.fake_claude()
        self.start(sid, project, pid=pid)
        self.hook({"hook_event_name": "PostToolUse", "session_id": sid, "cwd": str(project), "tool_name": "Write",
                   "tool_input": {"file_path": str(project / "a.md")}}, pid=pid)
        self.assertIsNotNone(self.read(project)["current_session"])
        self.kill(pid)


class TestGuards(HookBase):
    def test_headless_children_do_nothing(self):
        p = self.project("alpha")
        for var in ("PM_HEADLESS", "CLAUDE_AUTO_TITLE_INTERNAL", "CONFIG_DRIFT_REVIEW_CHILD"):
            out = self.hook({"hook_event_name": "SessionStart", "session_id": "s1", "cwd": str(p)}, extra_env={var: "1"})
            self.assertEqual(out, "")
        out = self.hook({"hook_event_name": "SessionStart", "session_id": "s1", "cwd": str(p)}, extra_env={"PM_DEPTH": "1"})
        self.assertEqual(out, "")
        self.assertIsNone(sessions.get_claim("s1"))

    def test_capture_records_the_native_payload(self):
        p = self.project("alpha")
        directory = self.tmp / "captures"
        out = self.hook({"hook_event_name": "SessionStart", "session_id": "s1", "cwd": str(p)},
                        extra_env={"PM_HOOK_CAPTURE_DIR": str(directory)})
        self.assertIn("alpha", out)
        files = sorted(directory.glob("*.json"))
        self.assertEqual(len(files), 1)
        self.assertTrue(files[0].name.startswith("claude-pm-hook-SessionStart-"))
        record = json.loads(files[0].read_text())
        self.assertEqual((record["client"], record["entry"]), ("claude", "pm-hook"))
        self.assertEqual(record["payload"]["hook_event_name"], "SessionStart")

    def test_bad_stdin_exits_zero_and_counts_error(self):
        env = dict(os.environ, CLAUDE_PID=str(self.pid))
        out = subprocess.run([str(HOOK)], input="not json", capture_output=True, text=True, env=env)
        self.assertEqual(out.returncode, 0)
        lines = (self.data / "errors.jsonl").read_text().splitlines()
        self.assertEqual(json.loads(lines[-1])["where"], "stdin")

    def test_handler_exception_is_recorded_not_raised(self):
        p = self.project("alpha")
        (p / ".pm-state.json").write_text("{broken")
        self.edit("s1", p, p / "README.md")
        self.assertTrue((self.data / "errors.jsonl").exists())


class TestSessionStart(HookBase):
    def test_resolved_project_gets_digest(self):
        p = self.project("alpha")
        out = json.loads(self.start("s1", p))
        ctx = out["hookSpecificOutput"]
        self.assertEqual(ctx["hookEventName"], "SessionStart")
        self.assertIn("alpha", ctx["additionalContext"])
        self.assertEqual(sessions.get_claim("s1")["candidate"], str(p))
        self.assertIsNone(self.read(p)["current_session"])  # lazy: no PM session yet

    def test_unresolved_is_silent(self):
        self.assertEqual(self.start("s1", self.tmp), "")

    def test_compact_adds_checkpoint_line(self):
        p = self.project("alpha")
        ctx = json.loads(self.start("s1", p, source="compact"))["hookSpecificOutput"]["additionalContext"]
        self.assertIn("compacted", ctx)


class TestLazyOpen(HookBase):
    def test_edit_under_project_opens(self):
        p = self.project("alpha")
        self.start("s1", p)
        self.edit("s1", p, p / "notes.md")
        cs = self.read(p)["current_session"]
        self.assertEqual(cs["focus"], "(auto) edits in alpha")
        self.assertEqual(sessions.get_claim("s1")["bound"], str(p))

    def test_edit_outside_project_does_not_open(self):
        p = self.project("alpha")
        self.start("s1", p)
        self.edit("s1", p, self.tmp / "elsewhere.md")
        self.assertIsNone(self.read(p)["current_session"])

    def test_commit_opens_and_counts(self):
        p = self.project("alpha")
        self.start("s1", p)
        self.bash("s1", p, 'git commit -m "x"')
        self.bash("s1", p, "git status && git commit -m y")
        self.assertEqual(self.read(p)["current_session"]["commits"], 2)

    def test_text_mentions_are_not_events(self):
        p = self.project("alpha")
        self.start("s1", p)
        self.bash("s1", p, 'echo "git commit -m x"')
        self.bash("s1", p, "cat <<'EOF'\ngh pr create --title x\nEOF")
        self.assertIsNone(self.read(p)["current_session"])

    def test_pr_create_records_link(self):
        p = self.project("alpha")
        self.start("s1", p)
        self.bash("s1", p, "gh pr create --draft --title t", stdout="https://github.com/o/r/pull/42\n")
        self.assertEqual(self.read(p)["links"]["pr"], "https://github.com/o/r/pull/42")

    def test_cwd_change_is_re_resolved(self):
        p = self.project("alpha")
        self.start("s1", self.tmp)  # unresolved at start
        self.edit("s1", p, p / "notes.md")  # later work happens inside the project
        self.assertIsNotNone(self.read(p)["current_session"])


class TestSessionEnd(HookBase):
    def test_end_closes_within_budget(self):
        p = self.project("alpha")
        self.start("s1", p)
        self.edit("s1", p, p / "notes.md")
        self.end("s1", p)
        data = self.read(p)
        self.assertIsNone(data["current_session"])
        self.assertEqual(len(data["sessions_history"]), 1)
        self.assertLess(self.elapsed, 1.5)

    def test_concurrent_sessions_close_on_last(self):
        p = self.project("alpha")
        pid2 = self.fake_claude()
        self.start("s1", p)
        self.start("s2", p, pid=pid2)
        self.edit("s1", p, p / "a.md")
        self.hook({"hook_event_name": "PostToolUse", "session_id": "s2", "cwd": str(p), "tool_name": "Edit",
                   "tool_input": {"file_path": str(p / "b.md")}}, pid=pid2)
        self.end("s1", p)
        self.assertIsNotNone(self.read(p)["current_session"])
        self.hook({"hook_event_name": "SessionEnd", "session_id": "s2", "cwd": str(p), "reason": "other"}, pid=pid2)
        data = self.read(p)
        self.assertIsNone(data["current_session"])
        self.assertEqual(len(data["sessions_history"]), 1)

    def test_unbound_end_is_a_no_op(self):
        p = self.project("alpha")
        self.start("s1", p)
        self.end("s1", p)
        self.assertEqual(self.read(p)["sessions_history"], [])


class TestReviewRegressions(HookBase):
    def test_non_object_stdin_exits_zero(self):
        env = dict(os.environ, CLAUDE_PID=str(self.pid))
        out = subprocess.run([str(HOOK)], input="[1, 2]", capture_output=True, text=True, env=env)
        self.assertEqual(out.returncode, 0)
        self.assertIn("stdin", (self.data / "errors.jsonl").read_text())

    def test_falsy_guard_values_do_not_disable_hooks(self):
        p = self.project("alpha")
        out = self.hook({"hook_event_name": "SessionStart", "session_id": "s1", "cwd": str(p)},
                        extra_env={"PM_HEADLESS": "0", "PM_DEPTH": ""})
        self.assertIn("alpha", out)

    def test_late_post_tool_use_after_end_does_not_reopen(self):
        p = self.project("alpha")
        self.start("s1", p)
        self.edit("s1", p, p / "a.md")
        self.end("s1", p)
        self.edit("s1", p, p / "b.md")
        self.bash("s1", p, "git commit -m late")
        data = self.read(p)
        self.assertIsNone(data["current_session"])
        self.assertEqual(len(data["sessions_history"]), 1)

    def test_pr_merge_does_not_open(self):
        p = self.project("alpha")
        self.start("s1", p)
        self.bash("s1", p, "gh pr merge 12 --squash")
        self.assertIsNone(self.read(p)["current_session"])

    def test_missing_dash_c_dir_does_not_open(self):
        p = self.project("alpha")
        self.start("s1", p)
        self.bash("s1", p, f'git -C "{p}/nope\nFocus: forged" commit -m x')
        self.assertIsNone(self.read(p)["current_session"])

    def test_auto_focus_uses_project_name(self):
        p = self.project("alpha")
        (p / "sub").mkdir()
        self.start("s1", p)
        self.bash("s1", p, f"git -C {p}/sub commit -m x")
        self.assertEqual(self.read(p)["current_session"]["focus"], "(auto) commit in alpha")

    def test_failing_sweep_still_prints_digest(self):
        bad = self.project("broken")
        self.bound_then_dead("s0", bad)
        (bad / ".pm-state.json").write_text("{corrupt")
        good = self.project("alpha")
        self.assertIn("alpha", self.start("s1", good))
        self.assertIn("alpha", self.start("s2", good))  # not wedged on the second start either

    def test_transcript_path_survives_later_events(self):
        p = self.project("alpha")
        self.hook({"hook_event_name": "SessionStart", "session_id": "s1", "cwd": str(p),
                   "transcript_path": "/t/s1.jsonl"})
        self.edit("s1", p, p / "a.md")
        self.assertEqual(sessions.get_claim("s1")["transcript_path"], "/t/s1.jsonl")

    def test_commit_reopens_a_session_closed_under_the_claim(self):
        p = self.project("alpha")
        self.start("s1", p)
        self.edit("s1", p, p / "a.md")
        data = self.read(p)
        data["current_session"] = None
        (p / ".pm-state.json").write_text(json.dumps(data))
        self.bash("s1", p, "git commit -m after-close")
        cs = self.read(p)["current_session"]
        self.assertIsNotNone(cs)
        self.assertEqual(cs["commits"], 1)


class TestJournalQueue(HookBase):
    """SessionEnd and the sweep queue a job; the worker is held off so the job stays inspectable."""

    def setUp(self):
        super().setUp()
        self.data.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(self.data / "journal.lock", os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)  # a spawned `pm journal run` returns at once

    def jobs(self, sid):
        queue = self.data / "queue"
        files = sorted(queue.glob("*.json")) if queue.exists() else []
        return [j for j in (json.loads(f.read_text()) for f in files) if j.get("session_id") == sid]

    def started(self, sid, cwd, pid=None):
        transcript = self.tmp / f"{sid}.jsonl"
        transcript.write_text("")
        self.hook({"hook_event_name": "SessionStart", "session_id": sid, "cwd": str(cwd),
                   "transcript_path": str(transcript)}, pid=pid)
        return transcript

    def test_session_end_queues_a_job_for_a_bound_session(self):
        p = self.project("alpha")
        transcript = self.started("s1", p)
        self.edit("s1", p, p / "a.md")
        self.end("s1", p)
        [job] = self.jobs("s1")
        self.assertEqual(job["transcript_path"], str(transcript))
        self.assertEqual(Path(job["bound"]), p)
        self.assertEqual(job["day"], time.strftime("%Y-%m-%d"))
        self.assertIsNone(self.read(p)["current_session"])

    def test_session_end_without_project_queues_nothing(self):
        self.started("s2", self.tmp)
        self.end("s2", self.tmp)
        self.assertEqual(self.jobs("s2"), [])

    def test_swept_bound_session_is_queued(self):
        p = self.project("alpha")
        pid = self.fake_claude()
        self.started("s3", p, pid=pid)
        self.hook({"hook_event_name": "PostToolUse", "session_id": "s3", "cwd": str(p), "tool_name": "Write",
                   "tool_input": {"file_path": str(p / "a.md")}}, pid=pid)
        self.kill(pid)
        self.start("s4", p)
        [job] = self.jobs("s3")
        self.assertEqual(Path(job["bound"]), p)

    def test_work_after_pm_session_end_is_queued_at_session_end(self):
        p = self.project("alpha")
        self.started("s7", p)
        self.edit("s7", p, p / "a.md")
        sessions.detach("s7")  # what `pm session-end` does, minus the queueing its caller adds
        self.assertTrue(sessions.is_ended("s7"))
        self.end("s7", p)
        [job] = self.jobs("s7")
        self.assertEqual(Path(job["bound"]), p)
        self.assertEqual(job["day"], time.strftime("%Y-%m-%d"))

    def test_dead_session_closed_by_another_bind_is_queued(self):
        p = self.project("alpha")
        pid_b = self.fake_claude()
        self.started("b", self.tmp, pid=pid_b)  # B is running before A dies, so no sweep sees A
        pid_a = self.fake_claude()
        self.started("a", p, pid=pid_a)
        write = {"hook_event_name": "PostToolUse", "cwd": str(p), "tool_name": "Write",
                 "tool_input": {"file_path": str(p / "a.md")}}
        self.hook({**write, "session_id": "a"}, pid=pid_a)
        self.kill(pid_a)
        self.hook({**write, "session_id": "b"}, pid=pid_b)
        [job] = self.jobs("a")
        self.assertEqual(Path(job["bound"]), p)

    def test_swept_candidate_only_session_is_queued(self):
        p = self.project("alpha")
        pid = self.fake_claude()
        self.started("s5", p, pid=pid)
        self.kill(pid)
        self.start("s6", p)
        [job] = self.jobs("s5")
        self.assertIsNone(job["bound"])
        self.assertTrue(job["candidate"])


class TestSweep(HookBase):
    def test_dead_session_is_closed_at_next_start(self):
        p = self.project("alpha")
        self.bound_then_dead("s1", p)
        ctx = json.loads(self.start("s2", p))["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Swept", ctx)
        hist = self.read(p)["sessions_history"]
        self.assertTrue(hist[-1]["summary"].startswith("[swept]"))


if __name__ == "__main__":
    unittest.main()
