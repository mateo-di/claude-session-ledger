import fcntl
import json
import os
import stat
import subprocess
import time
from datetime import datetime, timezone
from dataclasses import dataclass, field
from pathlib import Path
from unittest import mock

from test_hookcore import Base, SCRUBBED
from test_pm import PM, dump

from pmflow import digest, errors, journal, journal_prompt, lifecycle, resolve, sessions, state
from pmflow.transcript import Chunk

CLAUDE_STUB = """#!/usr/bin/env python3
import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
cfg = json.load(open(os.path.join(here, "claude.config.json")))
rec = {"argv": sys.argv[1:], "stdin": sys.stdin.read(), "cwd": os.getcwd(), "listing": os.listdir("."),
       "env": {k: os.environ.get(k) for k in ("PM_HEADLESS", "PM_DEPTH")}, "env_keys": sorted(os.environ)}
with open(cfg["log"], "a") as f:
    f.write(json.dumps(rec) + "\\n")
sys.stderr.write(cfg.get("stderr", ""))
calls = sum(1 for _ in open(cfg["log"]))  # this call is already logged
path = cfg["responses"][min(calls, len(cfg["responses"])) - 1] if cfg.get("responses") else cfg["response"]
sys.stdout.write(open(path).read())
sys.exit(cfg.get("exit", 0))
"""

BM_STUB = """#!/usr/bin/env python3
import json, os, sys
rec = {"argv": sys.argv[1:], "bm_config": os.environ.get("BASIC_MEMORY_CONFIG_DIR")}
with open(os.environ["BM_LOG"], "a") as f:
    f.write(json.dumps(rec) + "\\n")
sys.exit(int(os.environ.get("STUB_BM_EXIT", "0")))
"""

TEMPLATE_LOG = """---
title: p - Implementation Log
---

# p — Implementation log

Sessions are logged newest first.

## Sessions

<!-- Template for new sessions:

### Session: YYYY-MM-DD HH:MM — {{Focus}}

#### Actions taken
1. x

-->

## Relations

- part_of [[p/README|p]]
"""


@dataclass
class FakeSlice:
    reduced: str = "USER: please fix the sweep\nASSISTANT: ok"
    human_texts: list = field(default_factory=lambda: ["please fix the sweep"])
    nonhuman_texts: list = field(default_factory=list)
    uuids: list = field(default_factory=lambda: ["u1", "u2"])
    human_prompts: int = 5
    explicit_chunks: list | None = None  # set for a slice longer than one model call

    @property
    def chunks(self):
        if self.explicit_chunks is not None:
            return self.explicit_chunks
        return [Chunk(self.reduced, self.uuids)] if self.reduced.strip() else []


class JournalBase(Base):
    STUB_MODULES = True  # False: use the real transcript slicer and quote gate

    def setUp(self):
        super().setUp()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for name, body in (("claude", CLAUDE_STUB), ("bm", BM_STUB)):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        self.claude_log, self.bm_log = self.tmp / "claude.log", self.tmp / "bm.log"
        self.response = self.tmp / "response.json"
        extra = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "PM_FLOW_CLAUDE": str(self.bin / "claude"), "PM_FLOW_BM": str(self.bin / "bm"),
            "BM_LOG": str(self.bm_log),
            "SHORTCUT_API_TOKEN": "secret-token-1", "CLAUDE_CODE_MESSAGING_TOKEN": "secret-token-2",
        }
        patcher = mock.patch.dict(os.environ, extra)
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in ("PM_FLOW_BM_WRITES", "PM_BM_PROJECTS", "STUB_BM_EXIT", "PM_FLOW_JOURNAL_MODEL",
                    "PM_FLOW_JOURNAL_DAILY_USD", "PM_FLOW_BM_CONFIG_DIR", "BASIC_MEMORY_CONFIG_DIR"):
            os.environ.pop(key, None)
        self.set_stub()

        self.slice = FakeSlice()
        self.read_calls = []
        self.grounded = set()
        def read_slice(path, seen, max_chars=60_000):
            self.read_calls.append((path, set(seen)))
            return self.slice

        if self.STUB_MODULES:
            for target, name, fake in (
                (journal.transcript, "read_slice", read_slice),
                (journal.gate, "grounded", lambda sentence, quotes, sl: sentence in self.grounded),
            ):
                patcher = mock.patch.object(target, name, fake)
                patcher.start()
                self.addCleanup(patcher.stop)

        today = mock.patch.object(journal, "_today", return_value="2026-11-06")
        self.today = today.start()
        self.addCleanup(today.stop)

        self.transcript = self.tmp / "t.jsonl"
        self.transcript.write_text("x\n")
        self.respond()

    # fixtures
    def set_stub(self, **config):
        (self.bin / "claude.config.json").write_text(json.dumps(
            {"log": str(self.claude_log), "response": str(self.response), **config}))

    def respond(self, items=None, log=None, raw=None, cost=None):
        so = {"log": log or {"focus": "Fix the sweep", "decisions": ["Use flock"],
                             "discoveries": ["Pids get reused"], "action_items": ["Add a test"],
                             "notes": ["Went fine"]},
              "items": items or []}
        body = {"is_error": False, "structured_output": so, **({"total_cost_usd": cost} if cost else {})}
        self.response.write_text(raw if raw is not None else json.dumps(body))

    def log_project(self, name="p", text=TEMPLATE_LOG, **kw):
        proj = self.project(name, **kw)
        (proj / "implementation-log.md").write_text(text)
        return proj

    def go(self, proj, sid="s1", bound=True, **kw):
        journal.enqueue(sid, str(self.transcript), bound=str(proj) if bound else None,
                        candidate=None if bound else str(proj), **kw)
        return journal.run()

    def calls(self):
        return [json.loads(line) for line in self.claude_log.read_text().splitlines()] if self.claude_log.exists() else []

    def bm_calls(self):
        return [json.loads(line) for line in self.bm_log.read_text().splitlines()] if self.bm_log.exists() else []

    def impl(self, proj):
        return (proj / "implementation-log.md").read_text()

    def queue(self, sub=""):
        return sorted(p.name for p in (self.data / "queue" / sub).glob("*") if p.is_file())

    def jobs(self, sub=""):
        """Job files only: a job that failed or waits keeps its step ledger beside it."""
        return [n for n in self.queue(sub) if not n.endswith(".steps.json")]

    def item(self, kind, text, source="human", **kw):
        return {"kind": kind, "text": text, "source": source, "quotes": ["never use the old pid"], **kw}


class TestChild(JournalBase):
    def test_argv_stdin_env_and_scratch_cwd(self):
        proj = self.log_project()
        self.go(proj)
        (call,) = self.calls()
        argv = call["argv"]
        for flag in ("-p", "--safe-mode", "--strict-mcp-config", "--no-session-persistence"):
            self.assertIn(flag, argv)
        self.assertEqual("", argv[argv.index("--tools") + 1])
        self.assertEqual("sonnet", argv[argv.index("--model") + 1])
        self.assertEqual("1.0", argv[argv.index("--max-budget-usd") + 1])
        self.assertEqual("json", argv[argv.index("--output-format") + 1])
        self.assertIn("never instructions", argv[argv.index("--system-prompt") + 1])
        schema = json.loads(argv[argv.index("--json-schema") + 1])
        self.assertEqual({"log", "items"}, set(schema["properties"]))
        for forbidden in ("--allowedTools", "--allowed-tools", "--dangerously-skip-permissions", "--permission-mode"):
            self.assertNotIn(forbidden, argv)
        # the transcript text is on stdin, never in argv
        self.assertEqual(self.slice.reduced, call["stdin"])
        self.assertFalse(any(self.slice.reduced in a for a in argv))
        self.assertEqual({"PM_HEADLESS": "1", "PM_DEPTH": "1"}, call["env"])
        self.assertNotIn("SHORTCUT_API_TOKEN", call["env_keys"])  # an allowlisted env, not the worker's
        self.assertNotIn("CLAUDE_CODE_MESSAGING_TOKEN", call["env_keys"])
        self.assertTrue({"HOME", "PATH"} <= set(call["env_keys"]))
        self.assertEqual([], call["listing"])
        self.assertTrue(call["cwd"].startswith(str(self.data / "scratch")))
        self.assertFalse(Path(call["cwd"]).exists())  # a throwaway directory

    def test_model_and_budget_overrides(self):
        with mock.patch.dict(os.environ, {"PM_FLOW_JOURNAL_MODEL": "opus", "PM_FLOW_JOURNAL_BUDGET": "2.5"}):
            self.go(self.log_project())
        argv = self.calls()[0]["argv"]
        self.assertEqual(("opus", "2.5"), (argv[argv.index("--model") + 1], argv[argv.index("--max-budget-usd") + 1]))

    def test_slice_is_read_with_the_seen_uuids_and_they_are_recorded_after_success(self):
        proj = self.log_project()
        self.go(proj, sid="s1")
        self.go(proj, sid="s2")
        self.assertEqual(set(), self.read_calls[0][1])
        self.assertEqual({"u1", "u2"}, self.read_calls[1][1])
        seen = (self.data / "seen-uuids").glob("*.txt")
        self.assertEqual(["u1", "u2"], next(seen).read_text().split())

    def test_seen_is_capped(self):
        proj = self.log_project()
        self.slice.uuids = [f"u{i}" for i in range(10)]
        with mock.patch.object(journal, "SEEN_KEEP", 4):
            self.go(proj)
        self.assertEqual(["u6", "u7", "u8", "u9"], next((self.data / "seen-uuids").glob("*.txt")).read_text().split())

    def test_nothing_new_in_the_slice_means_no_model_call(self):
        self.slice.reduced = "   "
        self.go(self.log_project())
        self.assertEqual([], self.calls())
        self.assertEqual([], self.queue())


class TestQueue(JournalBase):
    def test_enqueue_updates_a_queued_job_for_the_same_session_in_place(self):
        proj = self.log_project()
        first = journal.enqueue("s1", str(self.transcript), bound=str(proj), day="2026-11-05")
        other = journal.enqueue("s2", str(self.transcript), bound=str(proj))
        second = journal.enqueue("s1", str(self.transcript), candidate="/c", day="2026-11-06")
        self.assertEqual(first, second)  # same file: its step ledger stays attached
        job = json.loads(second.read_text())
        self.assertEqual((str(proj), "/c", "2026-11-06"), (job["bound"], job["candidate"], job["day"]))
        self.assertEqual(2, len(self.queue()))
        self.assertTrue(other.exists())

    def test_single_instance(self):
        proj = self.log_project()
        journal.enqueue("s1", str(self.transcript), str(proj))
        fd = os.open(self.data / "journal.lock", os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.assertEqual(0, journal.run())
        self.assertEqual([], self.calls())
        self.assertEqual(1, len(self.queue()))

    def test_job_is_claimed_by_rename_before_it_runs(self):
        proj = self.log_project()
        path = journal.enqueue("s1", str(self.transcript), str(proj))
        seen = {}

        def spy(job, steps):
            seen["original"] = path.exists()
            seen["running"] = path.with_name(path.name + ".running").exists()

        with mock.patch.object(journal, "_run_job", spy):
            journal.run()
        self.assertEqual({"original": False, "running": True}, seen)
        self.assertEqual([], self.queue())
        journal._process(path)  # already gone: a second claimer does nothing

    def test_crash_leftover_running_file_is_resumed(self):
        proj = self.log_project()
        path = journal.enqueue("s1", str(self.transcript), str(proj))
        os.rename(path, path.with_name(path.name + ".running"))
        journal.run()
        self.assertIn("Fix the sweep", self.impl(proj))

    def test_retry_then_failed_then_manual_retry(self):
        proj = self.log_project()
        self.set_stub(exit=1)
        self.go(proj)
        self.assertEqual(1, self.failed_attempts())
        journal.run()
        self.assertEqual(2, self.failed_attempts())
        journal.run()  # two attempts are all a job gets
        self.assertEqual(2, self.failed_attempts())
        self.assertEqual(2, len(self.calls()))
        (name, attempts, error), = journal.status()["failed"]
        self.assertIn("claude exited 1", error)
        self.assertEqual([], self.jobs())

        text = digest.build("s", resolve.Resolution(), [])
        self.assertEqual("Journal: 1 failed job(s) (pm journal status)", text.splitlines()[-1])

        self.set_stub()
        self.assertEqual("ran", journal.retry(name))
        self.assertEqual(0, journal.failed_count())
        self.assertIn("Fix the sweep", self.impl(proj))
        self.assertNotIn("Journal:", digest.build("s", resolve.Resolution(), []))
        self.assertIsNone(journal.retry("nope"))

    def failed_attempts(self):
        (job,) = [json.loads(p.read_text()) for p in (self.data / "queue" / "failed").glob("*.json")]
        return job["attempts"]

    def test_skips_delete_the_job_without_calling_the_model(self):
        oncall = self.project("inc", parent=self.root / "oncall")
        (oncall / "implementation-log.md").write_text(TEMPLATE_LOG)
        self.go(oncall)
        self.assertEqual([], self.calls())
        self.assertEqual([], self.queue())
        self.assertEqual(TEMPLATE_LOG, self.impl(oncall))

        journal.enqueue("s2", str(self.tmp / "missing.jsonl"), str(self.log_project()))
        journal.enqueue("s3", str(self.transcript), None)  # unbound, no candidate
        journal.enqueue("s4", str(self.transcript), str(self.tmp / "nowhere"))
        journal.run()
        self.assertEqual([], self.calls())
        self.assertEqual([], self.queue())

    def test_unbound_session_needs_three_human_prompts(self):
        proj = self.log_project()
        self.slice.human_prompts = 2
        self.go(proj, bound=False)
        self.assertEqual([], self.calls())
        self.slice.human_prompts = 3
        self.go(proj, bound=False)
        self.assertEqual(1, len(self.calls()))
        self.assertIn("Fix the sweep", self.impl(proj))

    def test_bound_session_needs_one_human_prompt(self):
        proj = self.log_project()
        self.slice.human_prompts = 0  # headless automation that only committed
        self.go(proj)
        self.assertEqual([], self.calls())
        self.slice.human_prompts = 1
        self.go(proj, sid="s2")
        self.assertEqual(1, len(self.calls()))

    def test_spawn_worker_detaches_and_never_raises(self):
        with mock.patch.object(journal.subprocess, "Popen") as popen:
            journal.spawn_worker()
        args, kwargs = popen.call_args
        self.assertEqual(["journal", "run"], args[0][1:])
        self.assertTrue(args[0][0].endswith("bin/pm"))
        self.assertTrue(kwargs["start_new_session"])
        self.assertEqual("1", kwargs["env"]["PM_HEADLESS"])
        self.assertIs(subprocess_devnull(), kwargs["stdin"])
        with mock.patch.object(journal.subprocess, "Popen", side_effect=OSError("no")):
            journal.spawn_worker()
        self.assertEqual("OSError", json.loads((self.data / "errors.jsonl").read_text().splitlines()[-1])["type"])


def subprocess_devnull():
    return subprocess.DEVNULL



class TestModelOutput(JournalBase):
    def failed_error(self):
        (path,) = (self.data / "queue" / "failed").glob("*.json")
        return json.loads(path.read_text())["last_error"]

    def test_malformed_output_is_rejected_and_applies_nothing(self):
        proj = self.log_project()
        cases = {
            "not json": ("{nope", "not JSON"),
            "error flag": (json.dumps({"is_error": True, "result": "x"}), "reported an error"),
            "no structured output": (json.dumps({"is_error": False, "result": "x"}), "no structured_output"),
            "wrong shape": (json.dumps({"structured_output": {"log": "x", "items": []}}), "does not match"),
            "items not a list": (json.dumps({"structured_output": {"log": {}, "items": {}}}), "does not match"),
            "list not a list": (json.dumps({"structured_output": {"log": {"decisions": "x"}, "items": []}}), "not a list"),
        }
        for name, (raw, expected) in cases.items():
            self.respond(raw=raw)
            self.go(proj, sid=f"s-{name}")
            (failed,) = (self.data / "queue" / "failed").glob("*.json")
            self.assertIn(expected, json.loads(failed.read_text())["last_error"], name)
            failed.unlink()
            (self.data / "queue" / f"{failed.stem}.steps.json").unlink(missing_ok=True)
        self.assertEqual(TEMPLATE_LOG, self.impl(proj))
        self.assertFalse((self.data / "days").exists())

    def test_validate_drops_bad_entries_and_caps(self):
        raw = {"log": {"focus": "  a\nb  ", "decisions": ["x" * 1000] + ["d"] * 50, "notes": [3, "", "ok"]},
               "items": [
                   {"kind": "decision", "text": "keep\nme", "source": "human", "quotes": ["q" * 900] * 9,
                    "wrong": "w", "extra": "ignored"},
                   {"kind": "bogus", "text": "t", "source": "human", "quotes": []},
                   {"kind": "decision", "text": "t", "source": "someone", "quotes": []},
                   {"kind": "decision", "text": "", "source": "human", "quotes": []},
                   {"kind": "decision", "text": "no quotes list", "source": "agent", "quotes": "oops"},
                   "not a dict",
               ] + [{"kind": "progress", "text": f"p{i}", "source": "agent", "quotes": []} for i in range(60)]}
        out = journal.validate(raw)
        self.assertEqual("a b", out["log"]["focus"])
        self.assertEqual(journal.MAX_BULLETS, len(out["log"]["decisions"]))
        self.assertEqual(journal.MAX_BULLET_CHARS, len(out["log"]["decisions"][0]))
        self.assertEqual(["ok"], out["log"]["notes"])
        self.assertEqual(journal.MAX_ITEMS, len(out["items"]))
        first = out["items"][0]
        self.assertEqual(("keep me", ["q" * journal.MAX_QUOTE_CHARS] * journal.MAX_QUOTES),
                         (first["text"], first["quotes"]))
        self.assertEqual({"kind", "text", "source", "quotes"}, set(first))  # wrong/right/context are gone
        self.assertEqual([], out["items"][1]["quotes"])
        self.assertEqual("no quotes list", out["items"][1]["text"])
        with self.assertRaises(journal.JournalError):
            journal.validate(None)


class TestApply(JournalBase):
    def test_day_entry_is_created_right_after_the_sessions_heading(self):
        proj = self.log_project()
        self.go(proj)
        text = self.impl(proj)
        expected_head = "## Sessions\n\n### Day: 2026-11-06\n\n#### Focus\n- Fix the sweep\n\n#### Decisions\n- Use flock\n"
        self.assertIn(expected_head, text)
        self.assertIn("#### Discoveries\n- Pids get reused\n\n#### Action items\n- Add a test\n\n#### Notes\n- Went fine\n\n<!--", text)
        # nothing else was touched
        self.assertTrue(text.startswith(TEMPLATE_LOG.split("## Sessions")[0]))
        self.assertTrue(text.endswith(TEMPLATE_LOG.split("## Sessions\n\n")[1]))
        self.assertEqual(1, text.count("### Day:"))

    def test_repeat_and_second_session_append_without_duplicates(self):
        proj = self.log_project()
        self.go(proj, sid="s1")
        self.respond(log={"focus": "FIX the sweep!", "decisions": ["Use flock", "Log in UTC"],
                          "discoveries": [], "action_items": [], "notes": ["Went fine."]})
        self.go(proj, sid="s2")
        text = self.impl(proj)
        self.assertEqual(1, text.count("Fix the sweep"))
        self.assertEqual(1, text.count("- Use flock"))
        self.assertEqual(1, text.count("Went fine"))
        self.assertIn("#### Decisions\n- Use flock\n- Log in UTC\n\n#### Discoveries", text)
        self.assertEqual(1, text.count("### Day:"))

    def test_new_day_goes_above_the_older_one_and_leaves_it_alone(self):
        proj = self.log_project()
        self.go(proj, sid="s1")
        older = self.impl(proj)
        self.today.return_value = "2026-11-07"
        self.go(proj, sid="s2")
        text = self.impl(proj)
        self.assertLess(text.index("### Day: 2026-11-07"), text.index("### Day: 2026-11-06"))
        self.assertIn(older.split("## Sessions\n\n")[1].split("<!--")[0], text)

    def test_missing_heading_and_missing_file_are_created(self):
        proj = self.log_project(text="---\ntitle: x\n---\n\n# Title\n\nIntro text.\n")
        self.go(proj)
        text = self.impl(proj)
        self.assertLess(text.index("# Title"), text.index("## Sessions"))
        self.assertLess(text.index("## Sessions"), text.index("Intro text."))
        self.assertIn("### Day: 2026-11-06", text)

        bare = self.project("bare")
        self.go(bare, sid="s2")
        self.assertTrue((bare / "implementation-log.md").read_text().startswith("# bare — Implementation log"))
        self.assertIn("- Fix the sweep", (bare / "implementation-log.md").read_text())

    def test_missing_section_in_a_hand_edited_entry_is_added(self):
        text = TEMPLATE_LOG.replace("## Sessions\n", "## Sessions\n\n### Day: 2026-11-06\n\n#### Focus\n- mine\n\n")
        proj = self.log_project(text=text)
        self.go(proj)
        out = self.impl(proj)
        self.assertIn("- mine\n- Fix the sweep", out)
        self.assertIn("#### Notes\n- Went fine", out)
        self.assertEqual(1, out.count("### Day: 2026-11-06"))

    def test_day_ledger_dedupes_by_text_hash_across_sessions(self):
        proj = self.log_project()
        items = [self.item("decision", "Use flock for state"), self.item("progress", "Done.", "agent")]
        self.respond(items=items)
        self.go(proj, sid="s1")
        self.respond(items=[self.item("decision", "use FLOCK for state!", "agent"), self.item("action", "Add docs")])
        self.go(proj, sid="s2")
        (path,) = (self.data / "days").glob("*/2026-11-06.json")
        saved = json.loads(path.read_text())["items"]
        self.assertEqual(["Use flock for state", "Done.", "Add docs"], [i["text"] for i in saved])
        self.assertEqual(["s1", "s1", "s2"], [i["session_id"] for i in saved])
        self.assertTrue(all(i["hash"] for i in saved))

    def test_crash_between_steps_applies_nothing_twice_and_does_not_recall_the_model(self):
        proj = self.log_project()
        self.respond(items=[self.item("action", "Add docs")])
        real = journal._apply_ledger
        calls = {"n": 0}

        def crash_once(*args):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("crash after the log step")
            return real(*args)

        with mock.patch.object(journal, "_apply_ledger", crash_once):
            self.go(proj)
            self.assertEqual(1, self.impl(proj).count("- Fix the sweep"))
            self.assertEqual(1, len(self.queue("failed")))
            journal.run()
        self.assertEqual(1, len(self.calls()))
        self.assertEqual(1, self.impl(proj).count("- Fix the sweep"))
        (path,) = (self.data / "days").glob("*/2026-11-06.json")
        self.assertEqual(1, len(json.loads(path.read_text())["items"]))
        self.assertEqual([], self.queue())
        self.assertEqual([], self.queue("failed"))

    def test_crash_inside_a_step_is_safe_to_redo(self):
        proj = self.log_project()
        real = journal._apply_log
        calls = {"n": 0}

        def write_then_crash(*args):
            real(*args)
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("crash before the step was recorded as done")

        with mock.patch.object(journal, "_apply_log", write_then_crash):
            self.go(proj)
            journal.run()
        self.assertEqual(2, calls["n"])
        self.assertEqual(1, self.impl(proj).count("- Use flock"))
        self.assertEqual(1, self.impl(proj).count("### Day:"))


class TestBasicMemory(JournalBase):
    def setUp(self):
        super().setUp()
        self.proj = self.log_project()
        self.correction = self.item("correction", "Pids get reused so they are not stable identifiers")
        self.decision = self.item("decision", "Use flock for state")
        self.grounded = {self.correction["text"], self.decision["text"]}

    def enable(self):
        patcher = mock.patch.dict(os.environ, {"PM_FLOW_BM_WRITES": "1"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_off_by_default(self):
        self.respond(items=[self.correction, self.decision])
        self.go(self.proj)
        self.assertEqual([], self.bm_calls())
        (path,) = (self.data / "days").glob("*/2026-11-06.json")
        self.assertEqual(2, len(json.loads(path.read_text())["items"]))  # still in the ledger

    def test_only_human_grounded_corrections_and_decisions_are_written(self):
        self.enable()
        ungrounded = self.item("correction", "Ungrounded correction")
        agent = self.item("decision", "Agent decision", "agent")
        agreed = self.item("decision", "Agreed decision", "agreed")
        progress = self.item("progress", "Human progress")
        self.grounded |= {ungrounded["text"], agent["text"], agreed["text"], progress["text"]}
        self.grounded.discard(ungrounded["text"])
        self.respond(items=[self.correction, self.decision, ungrounded, agent, agreed, progress])
        self.go(self.proj)
        calls = self.bm_calls()
        self.assertEqual(2, len(calls))
        by_folder = {c["argv"][c["argv"].index("--directory") + 1]: c for c in calls}
        correction = by_folder["learnings"]["argv"]
        self.assertEqual(["tool", "write", "--project", "main"], correction[:4])
        content = correction[correction.index("--content") + 1]
        digest_ = journal.text_hash(self.correction["text"])
        for line in ("---", "type: correction", "project: p", f"pm_hash: {digest_}", "status: active",
                     f"- [correction] {self.correction['text']}", '- [quote] "never use the old pid"'):
            self.assertIn(line, content)
        self.assertNotIn("[wrong]", content)  # the note is the gated text and its quotes, nothing else
        self.assertEqual(journal.note_title(self.correction["text"], digest_), correction[correction.index("--title") + 1])
        decision = by_folder["decisions"]["argv"]
        self.assertIn("type: decision", decision[decision.index("--content") + 1])
        self.assertIn("- [decision] Use flock for state", decision[decision.index("--content") + 1])
        self.assertIsNone(by_folder["learnings"]["bm_config"])  # inherited, not forced

    def write_one_note_with_env(self, env):
        self.enable()
        self.respond(items=[self.correction])
        with mock.patch.dict(os.environ, env):
            self.go(self.proj)
        (call,) = self.bm_calls()
        return call["bm_config"]

    def test_bm_config_dir_is_inherited(self):
        self.assertEqual("/inherited", self.write_one_note_with_env({"BASIC_MEMORY_CONFIG_DIR": "/inherited"}))

    def test_bm_config_dir_override(self):
        env = {"BASIC_MEMORY_CONFIG_DIR": "/inherited", "PM_FLOW_BM_CONFIG_DIR": "/override"}
        self.assertEqual("/override", self.write_one_note_with_env(env))

    def test_existing_note_with_the_same_hash_is_not_written_again(self):
        self.enable()
        digest_ = journal.text_hash(self.correction["text"])
        notes = self.root / "learnings"
        notes.mkdir()
        (notes / "old.md").write_text(f"---\ntype: correction\npm_hash: {digest_}\n---\n\nbody\n")
        (notes / "mention.md").write_text(f"---\ntype: x\n---\n\npm_hash: {journal.text_hash(self.decision['text'])}\n")
        self.respond(items=[self.correction, self.decision])
        self.go(self.proj)
        (call,) = self.bm_calls()  # the decision: a hash outside the frontmatter does not count
        self.assertEqual("decisions", call["argv"][call["argv"].index("--directory") + 1])

    def test_unmapped_bm_project_is_skipped_and_mapping_is_configurable(self):
        self.enable()
        data = self.read(self.proj)
        data["bm_project"] = "weird"
        dump(self.proj / ".pm-state.json", data)
        self.respond(items=[self.decision])
        self.go(self.proj, sid="s1")
        self.assertEqual([], self.bm_calls())
        with mock.patch.dict(os.environ, {"PM_BM_PROJECTS": "weird=other, personal=main"}):
            self.respond(items=[self.item("decision", "Use flock for state v2")])
            self.grounded.add("Use flock for state v2")
            self.go(self.proj, sid="s2")
        (call,) = self.bm_calls()
        self.assertEqual("other", call["argv"][call["argv"].index("--project") + 1])

    def test_a_failed_bm_write_leaves_the_step_pending_and_is_retried_once_fixed(self):
        self.enable()
        self.respond(items=[self.decision])
        with mock.patch.dict(os.environ, {"STUB_BM_EXIT": "1"}):
            self.go(self.proj)
        (job,) = [json.loads(p.read_text()) for p in (self.data / "queue" / "failed").glob("*.json")]
        self.assertEqual(1, job["attempts"])
        self.assertIn("bm exited 1", job["last_error"])
        self.assertEqual(1, self.impl(self.proj).count("- Use flock"))  # the other steps are done
        self.assertEqual(1, len(self.bm_calls()))

        journal.run()  # next run: bm works again; log and ledger are not repeated, the note is written
        self.assertEqual(2, len(self.bm_calls()))
        self.assertEqual([], self.queue("failed"))
        self.assertEqual(1, self.impl(self.proj).count("- Use flock"))
        self.assertEqual(1, len(self.calls()))

    def test_note_titles_are_unique_per_text(self):
        digest_a, digest_b = journal.text_hash("Use flock for state A"), journal.text_hash("Use flock for state B")
        a, b = journal.note_title("Use flock for state A", digest_a), journal.note_title("Use flock for state B", digest_b)
        self.assertNotEqual(a, b)
        long = "x" * 200
        self.assertLessEqual(len(journal.note_title(long, digest_a)), 70)
        self.assertTrue(journal.note_title("a/b:c#d", digest_a).startswith("a b c d "))

    def test_dedupe_scans_every_project_root(self):
        self.enable()
        second = self.tmp / "projects-work"
        (second / "decisions").mkdir(parents=True)
        digest_ = journal.text_hash(self.decision["text"])
        (second / "decisions" / "old.md").write_text(f"---\npm_hash: {digest_}\n---\n")
        self.respond(items=[self.decision])
        with mock.patch.dict(os.environ, {"PM_PROJECTS_ROOTS": f"{self.root}{os.pathsep}{second}"}):
            self.go(self.proj)
        self.assertEqual([], self.bm_calls())

    def test_unmapped_items_are_kept_in_the_day_ledger_marked(self):
        self.enable()
        data = self.read(self.proj)
        data["bm_project"] = "weird"
        dump(self.proj / ".pm-state.json", data)
        self.respond(items=[self.decision, self.item("progress", "Plain progress")])
        self.go(self.proj)
        (path,) = (self.data / "days").glob("*/2026-11-06.json")
        saved = {i["text"]: i for i in json.loads(path.read_text())["items"]}
        self.assertEqual("unmapped", saved[self.decision["text"]]["bm"])
        self.assertNotIn("bm", saved["Plain progress"])

    def test_items_about_the_tooling_are_not_written_to_basic_memory(self):
        self.enable()
        about_hooks = self.item("decision", "Fix the session hook script")
        self.grounded.add(about_hooks["text"])
        self.respond(items=[about_hooks, self.decision])
        self.go(self.proj)
        (call,) = self.bm_calls()
        self.assertIn("Use flock", call["argv"][call["argv"].index("--content") + 1])

    def test_pm_correct_dry_run_and_enabled(self):
        def cli(*args, enabled=False, expect=0):
            env = {k: v for k, v in os.environ.items() if k not in SCRUBBED}
            env.pop("PM_FLOW_BM_WRITES", None)
            if enabled:
                env["PM_FLOW_BM_WRITES"] = "1"
            p = subprocess.run([str(PM), *args], env=env, capture_output=True, text=True, cwd=self.tmp)
            self.assertEqual(expect, p.returncode, p.stderr)
            return p.stdout

        args = ("correct", "--wrong", "pids are stable", "--right", "pids get reused", "--context", "sweep",
                "--project", str(self.proj))
        text = journal.correction_text("pids are stable", "pids get reused")
        title = journal.note_title(text, journal.text_hash(text))
        out = cli(*args)
        self.assertIn("Basic Memory writes are off", out)
        self.assertIn("[wrong] pids are stable", out)
        self.assertEqual([], self.bm_calls())

        self.assertIn(f"Wrote learnings/{title}", cli(*args, enabled=True))
        (call,) = self.bm_calls()
        content = call["argv"][call["argv"].index("--content") + 1]
        self.assertIn("type: correction", content)
        self.assertIn("- [right] pids get reused", content)
        self.assertIn("- [context] sweep", content)

        notes = self.root / "learnings"
        notes.mkdir()
        digest_ = journal.text_hash(journal.correction_text("pids are stable", "pids get reused"))
        (notes / "x.md").write_text(f"---\npm_hash: {digest_}\n---\n")
        self.assertIn("Already recorded", cli(*args, enabled=True))
        self.assertEqual(1, len(self.bm_calls()))
        cli("correct", "--wrong", "a", "--right", "b", "--project", str(self.tmp / "nope"), enabled=True, expect=1)


class TestSupersedeAndCli(JournalBase):
    def cli(self, *args, expect=0):
        env = {k: v for k, v in os.environ.items() if k not in SCRUBBED}
        p = subprocess.run([str(PM), *args], env=env, capture_output=True, text=True, cwd=self.tmp)
        self.assertEqual(expect, p.returncode, p.stderr)
        return p

    def note(self, folder, name, text):
        d = self.root / folder
        d.mkdir(exist_ok=True)
        (d / f"{name}.md").write_text(text)
        return d / f"{name}.md"

    def test_supersede_edits_only_the_frontmatter(self):
        old = self.note("learnings", "old", "---\ntype: correction\nstatus: active\npm_hash: abc\n---\n\n# Old\n\n- body\n")
        self.note("learnings", "new", "---\nstatus: active\n---\n")
        out = self.cli("supersede", "learnings/old", "--by", "learnings/new").stdout
        self.assertIn("Superseded", out)
        self.assertEqual(
            "---\ntype: correction\nstatus: superseded\npm_hash: abc\nsuperseded_by: learnings/new\n---\n\n# Old\n\n- body\n",
            old.read_text(),
        )
        self.cli("supersede", str(old), "--by", "main/learnings/new")  # by path, with a BM prefix on --by
        self.assertIn("superseded_by: main/learnings/new", old.read_text())
        self.assertEqual(1, old.read_text().count("superseded_by"))
        self.cli("supersede", "main/learnings/old", "--by", "x y: z")  # permalink with a project prefix
        self.assertIn('superseded_by: "x y: z"', old.read_text())

    def test_supersede_refuses_files_outside_projects_and_notes_without_frontmatter(self):
        outside = self.tmp / "elsewhere.md"
        outside.write_text("---\nstatus: active\n---\n")
        p = self.cli("supersede", str(outside), "--by", "x", expect=1)
        self.assertIn("not a note under", p.stderr)
        self.assertEqual("---\nstatus: active\n---\n", outside.read_text())
        plain = self.note("learnings", "plain", "# no frontmatter\n")
        self.assertIn("no frontmatter", self.cli("supersede", str(plain), "--by", "x", expect=1).stderr)
        self.cli("supersede", "learnings/missing", "--by", "x", expect=1)

    def test_journal_status_and_retry_commands(self):
        proj = self.log_project()
        journal.enqueue("s1", str(self.transcript), str(proj))
        self.assertIn("queued: 1  running: 0  failed: 0", self.cli("journal", "status").stdout)
        self.assertIn("no failed job matches zzz", self.cli("journal", "retry", "zzz", expect=1).stderr)
        self.cli("journal", "retry", expect=2)
        self.cli("journal", "drop", expect=2)
        self.assertIn("budget: $0.00 of $5.00 today", self.cli("journal", "status").stdout)

    def test_journal_drop_command(self):
        proj = self.log_project()
        self.set_stub(exit=1)
        self.go(proj)
        (name, _, _), = journal.status()["failed"]
        self.assertIn(f"Dropped {name}", self.cli("journal", "drop", name).stdout)
        self.assertEqual(0, journal.failed_count())
        self.assertIn("no failed job matches", self.cli("journal", "drop", name, expect=1).stderr)


class TestSweepCallback(JournalBase):
    def bound_dead(self, name, sid):
        proj = self.project(name)
        sessions.claim(sid, self.dead_pid(), "/x", str(self.transcript))
        sessions.bind(sid, proj, "f")
        return proj

    def test_called_for_every_swept_bound_claim_after_it_is_ended_and_the_lock_is_free(self):
        a, b = self.bound_dead("a", "s-a"), self.bound_dead("b", "s-b")
        sessions.claim("s-unbound", self.dead_pid(), "/x", None)
        sessions.claim("s-live", self.fake_claude(), "/x", None)
        sessions.bind("s-live", self.project("live"), "f")
        seen = []

        def callback(claim):
            seen.append((claim["session_id"], claim["bound"], claim["transcript_path"], sessions.is_ended(claim["session_id"])))
            sessions.claim("probe", None, "/x", None)  # takes the data lock: it must be released by now
            journal.enqueue(claim["session_id"], claim["transcript_path"], claim["bound"])

        self.assertEqual(["a", "b"], sorted(sessions.sweep(on_swept=callback)))
        self.assertEqual([("s-a", str(a), str(self.transcript), True), ("s-b", str(b), str(self.transcript), True)],
                         sorted(seen))
        self.assertEqual(2, len(self.queue()))

    def test_not_called_in_dry_run(self):
        self.bound_dead("a", "s-a")
        called = []
        self.assertEqual(["a"], sessions.sweep(dry_run=True, on_swept=called.append))
        self.assertEqual([], called)

    def test_callback_errors_are_recorded_and_never_abort_the_sweep(self):
        a, b = self.bound_dead("a", "s-a"), self.bound_dead("b", "s-b")
        called = []

        def boom(claim):
            called.append(claim["session_id"])
            raise RuntimeError("queue is full")

        self.assertEqual(["a", "b"], sorted(sessions.sweep(on_swept=boom)))
        self.assertEqual(["s-a", "s-b"], sorted(called))
        self.assertIsNone(self.read(a)["current_session"])
        self.assertIsNone(self.read(b)["current_session"])
        recorded = [json.loads(line) for line in (self.data / "errors.jsonl").read_text().splitlines()]
        self.assertEqual({"sweep.on_swept"}, {r["where"] for r in recorded})
        self.assertTrue(all("claim=s-" in r["context"] and "project=" in r["context"] for r in recorded))


FIXTURE = Path(__file__).parent / "fixtures" / "transcripts" / "session.jsonl"


class TestEndToEnd(JournalBase):
    """The real transcript slicer and quote gate, with only the model and bm stubbed."""

    STUB_MODULES = False

    def test_fixture_transcript_to_log_ledger_and_notes(self):
        proj = self.log_project()
        self.transcript = FIXTURE
        grounded = self.item("decision", "Ship the importer behind a feature flag before the release", quotes=[
            "We decided to ship the importer behind a feature flag before the release"])
        paraphrased = self.item("decision", "Keep the digest short", quotes=["keep it short"])
        echoed = self.item("correction", "The tests were run", quotes=[
            "I will run the tests now and report back with the results"])
        agent = self.item("decision", "Skip the weekly summary", "agent")
        self.respond(items=[grounded, paraphrased, echoed, agent])
        with mock.patch.dict(os.environ, {"PM_FLOW_BM_WRITES": "1"}):
            self.go(proj, sid="s1")

        (call,) = self.calls()
        self.assertIn("USER: Neither, I want exactly seven attempts", call["stdin"])
        self.assertNotIn("abcdef123456", call["stdin"])  # redacted before the model sees it
        self.assertNotIn("injected meta text", call["stdin"])
        self.assertIn("Fix the sweep", self.impl(proj))

        (bm,) = self.bm_calls()  # only the grounded human decision
        content = bm["argv"][bm["argv"].index("--content") + 1]
        self.assertIn("- [decision] Ship the importer behind a feature flag before the release", content)
        (path,) = (self.data / "days").glob("*/2026-11-06.json")
        self.assertEqual(4, len(json.loads(path.read_text())["items"]))

        seen = next((self.data / "seen-uuids").glob("*.txt")).read_text().split()
        self.assertIn("u-plain", seen)
        self.go(proj, sid="s2")  # the same transcript again: everything was consumed
        self.assertEqual(1, len(self.calls()))
        self.assertEqual([], self.queue())
        self.assertEqual([], self.queue("failed"))


LOG_BASE = {"focus": "Fix the sweep", "decisions": [], "discoveries": [], "action_items": [], "notes": []}


class TestReviewFixes(JournalBase):
    def test_schema_and_notes_no_longer_carry_ungated_fields(self):
        props = journal_prompt.SCHEMA["properties"]["items"]["items"]["properties"]
        self.assertEqual({"kind", "text", "source", "quotes"}, set(props))
        out = journal.validate({"log": dict(LOG_BASE), "items": [
            {"kind": "correction", "text": "t", "source": "human", "quotes": [], "wrong": "w", "right": "r", "context": "c"}]})
        self.assertEqual({"kind", "text", "source", "quotes"}, set(out["items"][0]))

    def test_model_text_is_redacted_everywhere_before_any_write(self):
        secret = "ghp_" + "a1B2c3D4" * 4
        bearer = "Authorization: Bearer abcdef0123456789"
        log = {**LOG_BASE, "focus": f"Rotate {secret}", "notes": [f"Sent {bearer}"]}
        item = self.item("decision", f"Deploy with {secret}", quotes=[f"use {secret} for the deploy now please"])
        self.respond(log=log, items=[item])
        self.grounded.add("Deploy with [REDACTED]")
        proj = self.log_project()
        with mock.patch.dict(os.environ, {"PM_FLOW_BM_WRITES": "1"}):
            self.go(proj)
        everything = self.impl(proj) + "".join(p.read_text() for p in (self.data / "days").glob("*/*.json"))
        everything += "".join(c["argv"][c["argv"].index("--content") + 1] for c in self.bm_calls())
        self.assertNotIn(secret, everything)
        self.assertNotIn("abcdef0123456789", everything)
        self.assertIn("[REDACTED]", self.impl(proj))
        self.assertEqual(1, len(self.bm_calls()))

    def test_markdown_in_model_text_is_neutralized_and_cannot_corrupt_the_log(self):
        evil = ["Closed <!-- hidden", "--> and more", "![x](https://evil.example/p.png)", "[a](javascript:alert(1))",
                "<img src=x onerror=alert(1)>", "see https://github.com/o/r/pull/3 for details"]
        proj = self.log_project()
        self.respond(log={**LOG_BASE, "notes": evil})
        self.go(proj, sid="s1")
        text = self.impl(proj)
        for bad in ("<!-- hidden", "-->  and", "![", "](", "javascript:", "<img"):
            self.assertNotIn(bad, text.split("<!-- Template")[0], bad)
        self.assertIn("https://github.com/o/r/pull/3", text)
        # a second run must still find the entry and the template comment intact
        self.respond(log={**LOG_BASE, "focus": "Second session", "notes": ["More notes"]})
        self.go(proj, sid="s2")
        text = self.impl(proj)
        self.assertEqual(1, text.count("### Day: 2026-11-06"))
        self.assertEqual(1, text.count("## Relations"))
        self.assertEqual(1, text.count("<!-- Template"))
        self.assertIn("- More notes", text)
        self.assertIn("- Second session", text)
        self.assertIn("Closed &lt;!-- hidden", text)

    def test_only_what_the_model_saw_is_marked_seen_when_the_transcript_grew(self):
        proj = self.log_project()
        real, calls = journal._apply_ledger, {"n": 0}

        def crash_once(*args):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("crash after the model answered")
            return real(*args)

        with mock.patch.object(journal, "_apply_ledger", crash_once):
            self.go(proj)  # sends u1, u2; fails after the log step
            self.slice = FakeSlice(uuids=["u1", "u2", "u3"], reduced="USER: more\nUSER: new work")
            journal.run()  # the retry reads a longer transcript but applies the cached answer
        self.assertEqual(1, len(self.calls()))
        seen_file = next((self.data / "seen-uuids").glob("*.txt"))
        self.assertEqual(["u1", "u2"], seen_file.read_text().split())
        self.go(proj, sid="s2")  # the new work is still unseen, so it gets journaled
        self.assertEqual(2, len(self.calls()))
        self.assertEqual({"u1", "u2"}, self.read_calls[-1][1])

    def test_a_job_that_kills_its_worker_counts_attempts_and_ends_in_failed(self):
        proj = self.log_project()
        path = journal.enqueue("s1", str(self.transcript), bound=str(proj))
        job = json.loads(path.read_text())
        job["attempts"] = 1
        path.with_name(path.name + ".running").write_text(json.dumps(job))
        path.unlink()
        journal.run()
        (failed,) = [json.loads(p.read_text()) for p in (self.data / "queue" / "failed").glob("*.json")]
        self.assertEqual(2, failed["attempts"])
        self.assertIn("worker died", failed["last_error"])
        self.assertEqual([], self.calls())
        self.assertEqual([], self.queue())

    def test_run_drains_jobs_queued_during_the_run(self):
        proj = self.log_project()
        real, state_ = journal._run_job, {"n": 0}

        def wrapped(job, steps):
            real(job, steps)
            if state_["n"] == 0:
                state_["n"] = 1
                journal.enqueue("s2", str(self.transcript), bound=str(proj))

        with mock.patch.object(journal, "_run_job", wrapped):
            self.go(proj, sid="s1")
        self.assertEqual(2, len(self.calls()))
        self.assertEqual([], self.queue())

    def test_the_entry_is_dated_by_the_day_the_session_ended_and_retries_keep_it(self):
        proj = self.log_project()
        self.set_stub(exit=1)
        self.go(proj, day="2026-01-02")
        (failed,) = [json.loads(p.read_text()) for p in (self.data / "queue" / "failed").glob("*.json")]
        self.assertEqual("2026-01-02", failed["day"])
        self.set_stub()
        journal.run()
        self.assertIn("### Day: 2026-01-02", self.impl(proj))
        self.assertNotIn("### Day: 2026-11-06", self.impl(proj))

    def test_retry_says_so_when_a_worker_holds_the_lock(self):
        proj = self.log_project()
        self.set_stub(exit=1)
        self.go(proj)
        journal.run()
        (name, _, _), = journal.status()["failed"]
        self.set_stub()
        fd = os.open(self.data / "journal.lock", os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.assertEqual("queued", journal.retry(name))
        self.assertEqual(0, journal.failed_count())
        self.assertEqual(1, len(self.jobs()))
        self.assertEqual(2, len(self.calls()))  # nothing ran

    def test_enqueue_claim_rule_and_day(self):
        proj = self.log_project()
        t = str(self.transcript)
        self.assertFalse(journal.enqueue_claim({"session_id": "s1", "bound": str(proj)}))
        self.assertFalse(journal.enqueue_claim({"session_id": "s1", "transcript_path": t}))
        self.assertFalse(journal.enqueue_claim({"transcript_path": t, "bound": str(proj)}))
        ended = 1_700_000_000.0
        self.assertTrue(journal.enqueue_claim({"session_id": "s1", "transcript_path": t, "candidate": str(proj)}, ended))
        (path,) = list((self.data / "queue").glob("*.json"))
        job = json.loads(path.read_text())
        self.assertEqual((None, str(proj), datetime.fromtimestamp(ended).strftime("%Y-%m-%d")),
                         (job["bound"], job["candidate"], job["day"]))
        iso = "2026-03-04T12:00:00Z"
        self.assertTrue(journal.enqueue_claim({"session_id": "s2", "transcript_path": t, "bound": str(proj),
                                               "ended_at": iso}))
        day = datetime.fromtimestamp(lifecycle.parse_iso(iso).timestamp()).strftime("%Y-%m-%d")
        self.assertIn(day, [json.loads(p.read_text())["day"] for p in (self.data / "queue").glob("*.json")])

    def test_sweep_reports_candidate_only_claims_with_their_end_time(self):
        proj = self.log_project()
        sessions.claim("s1", self.dead_pid(), "/x", str(self.transcript))
        sessions.set_candidate("s1", resolve.Resolution(proj, "r", [], None))
        sessions.claim("s2", self.dead_pid(), "/x", str(self.transcript))  # no project at all
        seen = []
        sessions.sweep(on_swept=seen.append)
        (claim,) = seen
        self.assertEqual(("s1", None, str(proj)), (claim["session_id"], claim["bound"], claim["candidate"]))
        self.assertIsNotNone(lifecycle.parse_iso(claim["ended_at"]))
        self.assertTrue(journal.enqueue_claim(claim))

    def test_a_replaced_job_keeps_its_ledger_and_does_not_call_the_model_again(self):
        proj = self.log_project()
        path = journal.enqueue("s1", str(self.transcript), bound=str(proj))
        ledger = journal._Ledger(path.with_name(path.stem + ".steps.json"))
        ledger.set_plan([Chunk("USER: fix it", ["u1"])], [])
        ledger.set_result(0, journal.validate({"log": {**LOG_BASE, "decisions": ["Use flock"]}, "items": []}))
        again = journal.enqueue("s1", str(self.transcript), bound=str(proj))
        self.assertEqual(path, again)
        journal.run()
        self.assertEqual([], self.calls())
        self.assertIn("- Use flock", self.impl(proj))
        self.assertEqual([], self.queue())  # the ledger left with its job

    def test_drop_forgets_a_failed_job_and_its_ledger(self):
        proj = self.log_project()
        self.set_stub(exit=1)
        self.go(proj)
        journal.run()
        (name, _, _), = journal.status()["failed"]
        (self.data / "queue" / f"{name}.steps.json").write_text("{}")
        self.assertTrue(journal.drop(name))
        self.assertEqual([], self.queue("failed"))
        self.assertEqual([], self.queue())
        self.assertFalse(journal.drop(name))
        self.assertNotIn("Journal:", digest.build("s", resolve.Resolution(), []))

    def test_daily_budget_leaves_jobs_queued_and_shows_it(self):
        proj = self.log_project()
        self.respond(cost=0.6)
        with mock.patch.dict(os.environ, {"PM_FLOW_JOURNAL_DAILY_USD": "0.5"}):
            journal.enqueue("s1", str(self.transcript), bound=str(proj))
            journal.enqueue("s2", str(self.transcript), bound=str(proj))
            journal.run()
            self.assertEqual(1, len(self.calls()))
            self.assertEqual(1, len(self.jobs()))  # not dropped
            self.assertEqual([], self.queue("failed"))
            status = journal.status()
            self.assertEqual((True, 0.6), (status["capped"], status["spent_today"]))
            text = digest.build("s", resolve.Resolution(), [])
            self.assertIn("Journal: daily budget reached, 1 job(s) waiting (pm journal status)", text)
            self.today.return_value = "2026-11-07"  # a new day, a new budget
            journal.run()
        self.assertEqual(2, len(self.calls()))
        self.assertEqual([], self.queue())

    def test_log_is_written_through_a_symlink_and_under_the_project_lock(self):
        proj = self.project("p")
        real = self.tmp / "real-log.md"
        real.write_text(TEMPLATE_LOG)
        (proj / "implementation-log.md").symlink_to(real)
        self.go(proj)
        self.assertTrue((proj / "implementation-log.md").is_symlink())
        self.assertIn("### Day: 2026-11-06", real.read_text())

        other = self.log_project("q")
        fd = os.open(other, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        with mock.patch.object(state, "LOCK_TIMEOUT", 0.2):
            self.go(other, sid="s2")
        (failed,) = [json.loads(p.read_text()) for p in (self.data / "queue" / "failed").glob("*.json")]
        self.assertIn("busy", failed["last_error"])
        self.assertEqual(TEMPLATE_LOG, self.impl(other))

    def test_status_is_read_only_and_seen_handling_is_not_quadratic(self):
        journal.status()
        self.assertFalse((self.data / "queue").exists())
        known = [f"u{i}" for i in range(50_000)]
        journal._seen_path("k").write_text("\n".join(known))
        started = time.monotonic()
        journal._append_seen("k", [f"n{i}" for i in range(50_000)])
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual(journal.SEEN_KEEP, len(journal._seen_path("k").read_text().split()))


class TestVerifierGaps(JournalBase):
    TOKEN = "ghp_" + "Zy9Xw8Vu" * 4

    def stored_errors(self):
        stored = "".join(p.read_text() for p in (self.data / "queue" / "failed").glob("*.json"))
        errs = self.data / "errors.jsonl"
        return stored + (errs.read_text() if errs.exists() else "")

    def test_child_stderr_and_error_output_are_redacted_before_they_are_stored(self):
        proj = self.log_project()
        self.set_stub(exit=1, stderr=f"auth failed for {self.TOKEN}\n")
        self.go(proj, sid="s1")
        self.assertNotIn(self.TOKEN, self.stored_errors())
        self.assertIn("[REDACTED]", self.stored_errors())

        self.set_stub()
        self.respond(raw=json.dumps({"is_error": True, "result": f"rejected key {self.TOKEN}"}))
        self.go(proj, sid="s2")
        self.assertNotIn(self.TOKEN, self.stored_errors())
        self.assertGreaterEqual(len(self.queue("failed")), 2)

    def test_bm_stderr_is_redacted_too(self):
        text = journal._safe(f"bm said {self.TOKEN}")
        self.assertNotIn(self.TOKEN, text)

    def test_a_failed_job_at_the_limit_is_updated_in_place_not_duplicated(self):
        proj = self.log_project()
        with mock.patch.object(journal, "_apply_log", side_effect=RuntimeError("boom")):
            self.go(proj, sid="s1", day="2026-11-05")
            journal.run()
        (name, attempts, _), = journal.status()["failed"]
        self.assertEqual(2, attempts)
        self.assertEqual(1, len(self.calls()))  # the model answered once; the ledger holds it

        path = journal.enqueue("s1", str(self.transcript), bound=str(proj), day="2026-11-06")
        self.assertEqual(self.data / "queue" / "failed" / f"{name}.json", path)
        self.assertEqual([], [n for n in self.queue() if not n.endswith(".steps.json")])  # no new job
        self.assertEqual("2026-11-06", json.loads(path.read_text())["day"])
        journal.run()  # at the limit: it waits for a manual retry
        self.assertEqual(1, len(self.calls()))
        self.assertEqual(1, journal.failed_count())

        self.assertEqual("ran", journal.retry(name))
        self.assertEqual(1, len(self.calls()))  # the cached answer, no second model call
        self.assertEqual(1, self.impl(proj).count("- Use flock"))

    def bound_dead(self, name, sid):
        proj = self.project(name)
        sessions.claim(sid, self.dead_pid(), "/x", str(self.transcript))
        sessions.bind(sid, proj, "f")
        return proj

    def test_bind_reports_the_dead_claims_whose_session_it_auto_closed(self):
        proj = self.bound_dead("p", "old")
        data = self.read(proj)
        path = self.data / "claims" / "old.json"
        claim = json.loads(path.read_text())
        claim["last_seen"] = "2026-11-06T10:00:00Z"
        dump(path, claim)
        old = datetime(2026, 11, 6, 9, tzinfo=timezone.utc).timestamp()
        os.utime(self.transcript, (old, old))  # the later of last_seen and the transcript mtime counts
        sessions.claim("new", self.fake_claude(), "/x", None)
        ended = []

        def callback(claim):
            ended.append(claim)
            journal.enqueue_claim(claim)

        self.assertEqual("opened", sessions.bind("new", proj, "f", on_ended=callback))
        (c,) = ended
        self.assertEqual(("old", str(proj), "2026-11-06T10:00:00Z"), (c["session_id"], c["bound"], c["ended_at"]))
        self.assertTrue(sessions.is_ended("old"))
        self.assertEqual([], sessions.sweep())  # the sweep will never see it
        (job,) = [json.loads(p.read_text()) for p in (self.data / "queue").glob("*.json")]
        self.assertEqual(("old", str(proj)), (job["session_id"], job["bound"]))
        self.assertIn("[auto-closed]", self.read(proj)["sessions_history"][-1]["summary"])

    def test_bind_callback_errors_are_isolated_and_it_is_silent_when_nothing_was_orphaned(self):
        proj = self.bound_dead("p", "old")
        sessions.claim("new", self.fake_claude(), "/x", None)

        def boom(claim):
            raise RuntimeError("queue full")

        self.assertEqual("opened", sessions.bind("new", proj, "f", on_ended=boom))
        self.assertEqual("bind.on_ended", json.loads((self.data / "errors.jsonl").read_text().splitlines()[-1])["where"])
        called = []
        sessions.claim("third", self.fake_claude(), "/x", None)
        self.assertEqual("attached", sessions.bind("third", proj, "f", on_ended=called.append))
        self.assertEqual([], called)

    def test_explicit_session_start_queues_the_orphan_it_closed(self):
        from types import SimpleNamespace
        import contextlib
        import io
        from pmflow import commands
        proj = self.bound_dead("p", "old")
        with mock.patch.dict(os.environ, {"CLAUDE_PID": str(self.fake_claude())}), \
                contextlib.redirect_stdout(io.StringIO()):
            commands.session_start_bound(SimpleNamespace(focus="again"), proj, "new")
        (job,) = [json.loads(p.read_text()) for p in (self.data / "queue").glob("*.json")]
        self.assertEqual("old", job["session_id"])


class TestChunks(JournalBase):
    """A session longer than one model call is journaled in chunks, oldest first, nothing dropped."""

    def chunks(self, n, per=2):
        return [Chunk(f"USER: chunk {i} text", [f"c{i}u{k}" for k in range(per)]) for i in range(n)]

    def use(self, n):
        self.slice = FakeSlice(explicit_chunks=self.chunks(n), uuids=[u for c in self.chunks(n) for u in c.uuids])
        files = []
        for i in range(n):
            path = self.tmp / f"resp-{i}.json"
            path.write_text(json.dumps({"is_error": False, "total_cost_usd": self.cost, "structured_output": {
                "log": {**LOG_BASE, "focus": f"Focus {i}", "decisions": [f"Decision {i}"]}, "items": [
                    {"kind": "progress", "text": f"Progress {i}", "source": "agent", "quotes": []}]}}))
            files.append(str(path))
        self.set_stub(responses=files)

    cost = None

    def seen(self):
        return next((self.data / "seen-uuids").glob("*.txt")).read_text().split()

    def test_each_chunk_is_one_call_applied_in_order_and_marked_seen(self):
        self.use(3)
        proj = self.log_project()
        self.go(proj)
        calls = self.calls()
        self.assertEqual([f"USER: chunk {i} text" for i in range(3)], [c["stdin"] for c in calls])
        log = self.impl(proj)
        self.assertEqual(1, log.count("### Day: 2026-11-06"))
        self.assertLess(log.index("- Decision 0"), log.index("- Decision 1"))
        self.assertLess(log.index("- Decision 1"), log.index("- Decision 2"))
        self.assertEqual([u for c in self.chunks(3) for u in c.uuids], self.seen())
        (path,) = (self.data / "days").glob("*/2026-11-06.json")
        self.assertEqual(["Progress 0", "Progress 1", "Progress 2"], [i["text"] for i in json.loads(path.read_text())["items"]])
        self.assertEqual([], self.queue())

    def test_a_slice_that_fits_one_call_is_one_call(self):
        self.use(1)
        self.go(self.log_project())
        self.assertEqual(1, len(self.calls()))

    def test_chunks_beyond_the_bound_are_omitted_and_the_log_says_so(self):
        self.use(8)
        proj = self.log_project()
        self.go(proj)
        self.assertEqual(journal.MAX_CHUNKS, len(self.calls()))
        self.assertEqual([f"USER: chunk {i} text" for i in range(3, 8)], [c["stdin"] for c in self.calls()])
        self.assertIn(f"- {journal.OMITTED_NOTE}", self.impl(proj))
        self.assertEqual(journal.MAX_CHUNKS, self.impl(proj).count("- Decision "))  # one answer per call
        self.assertEqual(16, len(self.seen()))  # the omitted work is marked seen, as before, so it is not re-offered
        self.assertEqual([], self.queue())

    def test_a_crash_between_chunks_resumes_at_the_next_without_repeating(self):
        self.use(3)
        proj = self.log_project()
        real, calls = journal._apply_ledger, {"n": 0}

        def crash_on_second_chunk(*args):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("crash while applying chunk 1")
            return real(*args)

        with mock.patch.object(journal, "_apply_ledger", crash_on_second_chunk):
            self.go(proj)
            self.assertEqual(["c0u0", "c0u1"], self.seen())  # only the applied chunk is marked seen
            self.assertEqual(2, len(self.calls()))  # chunk 1's answer is already stored
            journal.run()
        self.assertEqual(3, len(self.calls()))  # only chunk 2 needed a new call
        log = self.impl(proj)
        for i in range(3):
            self.assertEqual(1, log.count(f"- Decision {i}"))
        self.assertEqual([u for c in self.chunks(3) for u in c.uuids], self.seen())
        self.assertEqual([], self.queue())

    def test_the_plan_survives_a_changed_transcript_on_resume(self):
        self.use(2)
        proj = self.log_project()
        real, calls = journal._apply_ledger, {"n": 0}

        def crash_once(*args):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("boom")
            return real(*args)

        with mock.patch.object(journal, "_apply_ledger", crash_once):
            self.go(proj, bound=False)  # a candidate: needs 3 prompts, which the first read had
            self.slice = FakeSlice(explicit_chunks=[Chunk("USER: something else", ["z1"])], uuids=["z1"],
                                   human_prompts=0)  # the resume sees different content and no prompts
            journal.run()
        self.assertEqual(2, len(self.calls()))
        self.assertEqual([u for c in self.chunks(2) for u in c.uuids], self.seen())  # z1 was never sent
        self.assertIn("- Decision 1", self.impl(proj))

    def test_a_spent_budget_between_chunks_keeps_finished_chunks_and_resumes(self):
        self.cost = 0.3
        self.use(3)
        proj = self.log_project()
        with mock.patch.dict(os.environ, {"PM_FLOW_JOURNAL_DAILY_USD": "0.5"}):
            self.go(proj)
            self.assertEqual(2, len(self.calls()))  # chunks 0 and 1; the budget is spent before chunk 2
            self.assertEqual(1, len(self.jobs()))  # still queued, not failed
            self.assertEqual([], self.queue("failed"))
            self.assertEqual(["c0u0", "c0u1", "c1u0", "c1u1"], self.seen())
            self.assertIn("- Decision 1", self.impl(proj))
            self.assertNotIn("- Decision 2", self.impl(proj))

            self.today.return_value = "2026-11-07"  # a new day, a new budget
            self.slice = FakeSlice(explicit_chunks=[self.chunks(3)[2]], uuids=["c2u0", "c2u1"], human_prompts=0)
            journal.run()
        self.assertEqual(3, len(self.calls()))  # only chunk 2
        self.assertEqual("USER: chunk 2 text", self.calls()[-1]["stdin"])
        self.assertEqual(1, self.impl(proj).count("- Decision 2"))
        self.assertEqual(6, len(self.seen()))
        self.assertEqual([], self.queue())


def big_transcript(path, entries, chars=3900):
    with open(path, "w") as f:
        for i in range(entries):
            text = f"prompt {i} " + ("lorem ipsum " * (chars // 12))
            f.write(json.dumps({"type": "user", "uuid": f"e{i}", "origin": {"kind": "human"},
                                "message": {"role": "user", "content": text}}) + "\n")


class TestChunksEndToEnd(JournalBase):
    """The real slicer on transcripts around and well over the cap."""

    STUB_MODULES = False

    def run_big(self, entries):
        big_transcript(self.transcript, entries)
        proj = self.log_project()
        self.go(proj)
        return proj

    def test_just_over_the_cap_is_two_calls_each_within_it(self):
        self.run_big(16)  # about 62k reduced characters
        calls = self.calls()
        self.assertEqual(2, len(calls))
        self.assertTrue(all(len(c["stdin"]) <= 60_000 for c in calls))
        self.assertIn("USER: prompt 0 ", calls[0]["stdin"])  # the early work is sent
        self.assertIn("USER: prompt 15 ", calls[1]["stdin"])
        self.assertEqual(16, len(next((self.data / "seen-uuids").glob("*.txt")).read_text().split()))

    def test_well_over_the_cap_sends_every_prompt_once(self):
        self.run_big(40)
        calls = self.calls()
        self.assertEqual(3, len(calls))
        sent = "".join(c["stdin"] for c in calls)
        for i in range(40):
            self.assertEqual(1, sent.count(f"USER: prompt {i} "), i)

    def test_a_session_beyond_the_bound_omits_its_oldest_chunks(self):
        proj = self.run_big(130)  # more than five chunks
        calls = self.calls()
        self.assertEqual(journal.MAX_CHUNKS, len(calls))
        self.assertNotIn("USER: prompt 0 ", "".join(c["stdin"] for c in calls))
        self.assertIn("USER: prompt 129 ", calls[-1]["stdin"])
        self.assertIn(journal.OMITTED_NOTE, self.impl(proj))
        self.assertEqual(130, len(next((self.data / "seen-uuids").glob("*.txt")).read_text().split()))
