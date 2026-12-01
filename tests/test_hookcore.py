import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from test_pm import PM, dump, iso, v3_state

from pmflow import digest, errors, events, paths, resolve, sessions, state

SLEEP = shutil.which("sleep")
SCRUBBED = ("CLAUDE_CODE_SESSION_ID", "CLAUDE_PID", "PM_FLOW_BM_WRITES")


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.root = self.tmp / "projects"
        self.root.mkdir()
        self.data = self.tmp / "data"
        self.env = {
            "HOME": str(self.tmp),
            "PM_FLOW_DATA": str(self.data),
            "PM_PROJECTS_ROOTS": str(self.root),
            # The hook spawns the journal worker; it must never reach the real claude or bm.
            "PM_FLOW_CLAUDE": "/bin/false",
            "PM_FLOW_BM": "/bin/false",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
        }
        patcher = mock.patch.dict(os.environ, self.env)
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in SCRUBBED:
            os.environ.pop(key, None)
        self.procs = []
        self.addCleanup(self._reap)

    def _reap(self):
        for p in self.procs:
            p.kill()
            p.wait()

    # fixtures
    def project(self, name, status="active", ticket=None, session=None, history=None, parent=None):
        d = (parent or self.root) / name
        d.mkdir(parents=True)
        data = v3_state(name, session)
        data["health"]["status"] = status
        data["links"]["ticket"] = ticket
        data["sessions_history"] = history or []
        dump(d / ".pm-state.json", data)
        return d

    def read(self, project_dir):
        return json.loads((Path(project_dir) / ".pm-state.json").read_text())

    def repo(self, name, branch="main", origin=None):
        d = self.tmp / name
        d.mkdir()
        self.git(d, "init", "-q", "-b", branch)
        self.git(d, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")
        if origin:
            self.git(d, "remote", "add", "origin", origin)
        return d

    def git(self, cwd, *args):
        subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, env=os.environ)

    # processes
    def pm(self, *args, cwd=None, code=0):
        p = subprocess.run([str(PM), *map(str, args)], cwd=cwd or self.tmp, env=os.environ,
                           capture_output=True, text=True)
        if code is not None:
            self.assertEqual(code, p.returncode, p.stdout + p.stderr)
        return p

    def fake_claude(self):
        p = subprocess.Popen(["claude", "60"], executable=SLEEP)
        self.procs.append(p)
        for _ in range(200):  # /proc/<pid>/cmdline is empty until the exec has finished
            if b"claude" in Path(f"/proc/{p.pid}/cmdline").read_bytes():
                return p.pid
            time.sleep(0.01)
        self.fail("fake claude did not start")

    def other_process(self):
        p = subprocess.Popen([SLEEP, "60"])
        self.procs.append(p)
        return p.pid

    def dead_pid(self):
        p = subprocess.Popen([SLEEP, "0"])
        p.wait()
        return p.pid

    def new_claim(self, sid, pid, cwd="/x"):
        return sessions.claim(sid, pid, cwd, None)


class TestResolve(Base):
    def test_nearest_ancestor_including_nested(self):
        outer = self.project("outer")
        (outer / "sub" / "deep").mkdir(parents=True)
        self.assertEqual(outer, resolve.resolve(str(outer / "sub" / "deep")).project_dir)
        oncall = self.root / "oncall"
        inc = self.project("inc", parent=oncall)
        (inc / "x").mkdir()
        self.assertEqual(inc, resolve.resolve(str(inc / "x")).project_dir)

    def test_meta_and_outside_roots_do_not_resolve(self):
        meta = self.project("meta")
        (meta / "x").mkdir()
        self.assertIsNone(resolve.resolve(str(meta / "x")).project_dir)
        outside = self.tmp / "elsewhere"
        outside.mkdir()
        dump(outside / ".pm-state.json", v3_state("elsewhere"))
        self.assertIsNone(resolve.resolve(str(outside)).project_dir)

    def test_inactive_project(self):
        for status in ("completed", "archived"):
            d = self.project(f"done-{status}", status=status)
            res = resolve.resolve(str(d))
            self.assertIsNone(res.project_dir)
            self.assertEqual(f"inactive: done-{status}", res.reason)

    def test_branch_ticket_single_match(self):
        a = self.project("a", ticket="SC-100001")
        self.project("b", ticket="TBD")
        repo = self.repo("repo", branch="sc-100001/fix")
        res = resolve.resolve(str(repo))
        self.assertEqual(a, res.project_dir)
        self.assertEqual(str(repo), res.repo_root)

    def test_branch_ticket_ambiguous(self):
        a = self.project("a", ticket="100001")
        b = self.project("b", ticket="SC-111111, SC-100001")
        res = resolve.resolve(str(self.repo("repo", branch="sc-100001/x")))
        self.assertIsNone(res.project_dir)
        self.assertEqual({a, b}, set(res.ambiguous))

    def test_branch_ticket_ignores_inactive_and_migrated(self):
        self.project("old", status="completed", ticket="100001")
        moved = self.project("moved", ticket="100001")
        (moved / "MIGRATED_TO.md").write_text("x\n")
        live = self.project("live", ticket="100001")
        res = resolve.resolve(str(self.repo("repo", branch="feat/sc-100001-x")))
        self.assertEqual(live, res.project_dir)

    def test_no_ticket_branch_or_no_repo(self):
        self.project("a", ticket="100001")
        self.assertIsNone(resolve.resolve(str(self.repo("repo", branch="main"))).project_dir)
        plain = self.tmp / "plain"
        plain.mkdir()
        res = resolve.resolve(str(plain))
        self.assertIsNone(res.project_dir)
        self.assertIsNone(res.repo_root)

    def test_ticket_normalization(self):
        self.assertEqual(["100001"], resolve.ticket_numbers("100001"))
        self.assertEqual(["100003", "100004"], resolve.ticket_numbers("SC-100003, SC-100004"))
        self.assertEqual([], resolve.ticket_numbers("TBD"))
        self.assertEqual([], resolve.ticket_numbers(None))
        self.assertEqual(["100002"], resolve.ticket_numbers("https://app.shortcut.com/acme/story/100002/foo"))
        self.assertEqual(["100002"], resolve.ticket_numbers("sc-100002"))

    def test_index_is_cached_and_refreshed_by_mtime(self):
        a = self.project("a", ticket="100001")
        repo = self.repo("repo", branch="sc-100001/x")
        self.assertEqual(a, resolve.resolve(str(repo)).project_dir)
        self.assertTrue((self.data / "index.json").exists())
        pm = a / ".pm-state.json"
        data = self.read(a)
        data["links"]["ticket"] = "999999"
        dump(pm, data)
        ns = pm.stat().st_mtime_ns + 10**9
        os.utime(pm, ns=(ns, ns))
        self.assertIsNone(resolve.resolve(str(repo)).project_dir)


class TestSessions(Base):
    def test_claim_keeps_bound_on_update(self):
        self.new_claim("s1", 1)
        proj = self.project("p")
        sessions.bind("s1", proj, "f")
        c = sessions.claim("s1", 2, "/y", "/t.jsonl")
        self.assertEqual(str(proj), c["bound"])
        self.assertEqual((2, "/y", "/t.jsonl"), (c["claude_pid"], c["cwd"], c["transcript_path"]))
        self.assertNotIn("commits", c)

    def test_get_claim_is_read_only_and_claims_are_written_atomically(self):
        self.assertIsNone(sessions.get_claim("missing"))
        created = self.new_claim("s1", 7, "/x")
        self.assertEqual(created, sessions.get_claim("s1"))
        proj = self.project("p")
        sessions.set_candidate("s1", resolve.Resolution(proj, "r", [], "/repo"))
        sessions.bind("s1", proj, "f")
        got = sessions.get_claim("s1")
        self.assertEqual(set(created), set(got))
        self.assertIsInstance(got["candidate"], str)
        self.assertIsInstance(got["bound"], str)
        sessions.set_candidate("s1", resolve.Resolution(None, "r", [], None))
        self.assertIsNone(sessions.get_claim("s1")["candidate"])
        sessions.detach("s1")
        self.assertIsNone(sessions.get_claim("s1"))
        # temp-file-plus-rename leaves no stray files behind
        names = {p.name for d in (self.data / "claims", self.data / "claims" / "done", self.data / "projects")
                 for p in d.iterdir() if p.is_file()}
        self.assertEqual(["s1.json"], sorted(n for n in names if n == "s1.json"))
        self.assertEqual(1, len([n for n in names if n.startswith("p-") and n.endswith(".json")]))

    def test_same_named_projects_in_different_roots_do_not_collide(self):
        other_root = self.tmp / "projects-work"
        other_root.mkdir()
        a = self.project("same")
        b = self.project("same", parent=other_root)
        self.new_claim("s1", self.fake_claude())
        self.new_claim("s2", self.fake_claude())
        sessions.bind("s1", a, "f")
        self.assertEqual("opened", sessions.bind("s2", b, "g"))
        self.assertEqual(["s1"], sessions.attached(a))
        self.assertEqual(["s2"], sessions.attached(b))
        self.assertEqual("closed", sessions.detach("s1"))
        self.assertIsNotNone(self.read(b)["current_session"])
        self.assertEqual(["s2"], sessions.attached(b))

    def test_set_candidate(self):
        self.new_claim("s1", 1)
        proj = self.project("p")
        sessions.set_candidate("s1", resolve.Resolution(proj, "r", [], "/repo"))
        c = sessions.get_claim("s1")
        self.assertEqual((str(proj), "/repo"), (c["candidate"], c["repo_root"]))

    def test_bind_open_attach_already(self):
        proj = self.project("p")
        self.new_claim("s1", self.fake_claude())
        self.new_claim("s2", self.fake_claude())
        self.assertEqual("opened", sessions.bind("s1", proj, "focus"))
        self.assertEqual("already", sessions.bind("s1", proj, "focus"))
        self.assertEqual("attached", sessions.bind("s2", proj, "other"))
        data = self.read(proj)
        self.assertEqual("focus", data["current_session"]["focus"])
        self.assertEqual(2, data["stats"]["total_sessions"])  # fixture starts at 1; attach adds none
        self.assertEqual(["s1", "s2"], sessions.attached(proj))
        self.assertEqual([], data["sessions_history"])

    def test_bind_autocloses_session_with_no_live_claim(self):
        proj = self.project("p")
        self.new_claim("s1", self.dead_pid())
        self.new_claim("s2", self.fake_claude())
        sessions.bind("s1", proj, "first")
        self.assertEqual("opened", sessions.bind("s2", proj, "second"))
        data = self.read(proj)
        self.assertEqual("second", data["current_session"]["focus"])
        self.assertEqual(3, data["stats"]["total_sessions"])
        self.assertTrue(data["sessions_history"][0]["summary"].startswith("[auto-closed]"))

    def test_two_sessions_close_only_on_last_detach(self):
        proj = self.project("p")
        self.new_claim("s1", self.fake_claude())
        self.new_claim("s2", self.fake_claude())
        sessions.bind("s1", proj, "f")
        sessions.bind("s2", proj, "f")
        self.assertEqual("detached", sessions.detach("s1"))
        self.assertIsNotNone(self.read(proj)["current_session"])
        self.assertEqual("closed", sessions.detach("s2", summary="done"))
        data = self.read(proj)
        self.assertIsNone(data["current_session"])
        self.assertEqual(["done"], [h["summary"] for h in data["sessions_history"]])
        self.assertEqual([], sessions.attached(proj))
        self.assertEqual([], sessions.claims_list())
        self.assertTrue((self.data / "claims" / "done" / "s2.json").exists())

    def test_detach_unbound(self):
        self.new_claim("s1", 1)
        self.assertEqual("unbound", sessions.detach("s1"))
        self.assertEqual("unbound", sessions.detach("nope"))
        self.assertIsNotNone(sessions.get_claim("s1"))

    def test_detach_keeps_list_shaped_commits(self):
        proj = self.project("p")
        self.new_claim("s1", self.fake_claude())
        sessions.bind("s1", proj, "f")
        data = self.read(proj)
        data["current_session"]["commits"] = [{"sha": "a"}, {"sha": "b"}]
        dump(proj / ".pm-state.json", data)
        sessions.detach("s1")
        entry = self.read(proj)["sessions_history"][0]
        self.assertEqual(2, entry["commits"])
        self.assertEqual([{"sha": "a"}, {"sha": "b"}], entry["commit_details"])

    def test_record_commit_and_set_pr(self):
        proj = self.project("p")
        self.new_claim("s1", self.fake_claude())
        sessions.record_commit("s1")  # unbound: no-op
        sessions.bind("s1", proj, "f")
        sessions.record_commit("s1")
        sessions.record_commit("s1")
        sessions.set_pr("s1", "https://github.com/o/r/pull/3")
        data = self.read(proj)
        self.assertEqual(2, data["current_session"]["commits"])
        self.assertEqual("https://github.com/o/r/pull/3", data["links"]["pr"])
        self.assertNotIn("commits", sessions.get_claim("s1"))

        data["current_session"]["commits"] = [{"sha": "a"}]
        dump(proj / ".pm-state.json", data)
        sessions.record_commit("s1")
        self.assertEqual([{"sha": "a"}, {"source": "hook"}], self.read(proj)["current_session"]["commits"])

    def test_rebind_to_another_project_closes_the_first(self):
        a, b = self.project("a"), self.project("b")
        self.new_claim("s1", self.fake_claude())
        sessions.bind("s1", a, "f")
        self.assertEqual("opened", sessions.bind("s1", b, "g"))
        self.assertIsNone(self.read(a)["current_session"])
        self.assertEqual(1, len(self.read(a)["sessions_history"]))
        self.assertEqual(str(b), sessions.get_claim("s1")["bound"])

    def test_alive(self):
        self.assertTrue(sessions.alive(self.fake_claude()))
        self.assertFalse(sessions.alive(self.other_process()))  # live, but not a claude
        self.assertFalse(sessions.alive(self.dead_pid()))
        self.assertFalse(sessions.alive(None))

    def test_sweep_closes_dead_claims_only(self):
        dead_proj, fake_proj, other_proj = self.project("dead"), self.project("fake"), self.project("other")
        self.new_claim("dead", self.dead_pid())
        self.new_claim("fake", self.fake_claude())
        self.new_claim("other", self.other_process())
        for sid, proj in (("dead", dead_proj), ("fake", fake_proj), ("other", other_proj)):
            sessions.bind(sid, proj, "f")
        self.new_claim("unbound-dead", self.dead_pid())

        self.assertEqual(["dead", "other"], sorted(sessions.sweep(dry_run=True)))
        self.assertIsNotNone(self.read(dead_proj)["current_session"])

        # the live pid whose cmdline lacks "claude" counts as gone (pid reuse); the live claude does not
        self.assertEqual(["dead", "other"], sorted(sessions.sweep()))
        self.assertIsNone(self.read(dead_proj)["current_session"])
        self.assertTrue(self.read(dead_proj)["sessions_history"][0]["summary"].startswith("[swept]"))
        self.assertIsNone(self.read(other_proj)["current_session"])
        self.assertIsNotNone(self.read(fake_proj)["current_session"])
        self.assertEqual(["fake"], [c["session_id"] for c in sessions.claims_list()])
        done = {p.stem for p in (self.data / "claims" / "done").glob("*.json")}
        self.assertEqual({"dead", "other", "unbound-dead"}, done)

    def test_live_claude_is_not_swept(self):
        proj = self.project("p")
        self.new_claim("s1", self.fake_claude())
        sessions.bind("s1", proj, "f")
        self.assertEqual([], sessions.sweep())
        self.assertIsNotNone(self.read(proj)["current_session"])


class TestEvents(Base):
    def kinds(self, cmd, cwd="/work/repo"):
        return [(e.kind, e.repo_dir, e.repo_slug, e.pr_ref) for e in events.parse_bash(cmd, cwd)]

    def test_not_a_command(self):
        self.assertEqual([], self.kinds('echo "gh pr create"'))
        self.assertEqual([], self.kinds("cat <<'EOF'\ngh pr create\ngit commit -m x\nEOF"))
        self.assertEqual([], self.kinds("git status"))
        self.assertEqual([], self.kinds('git commit -m "unterminated'))
        self.assertEqual([], self.kinds("ls | grep git"))

    def test_commit_push_variants(self):
        self.assertEqual([("commit", "/work/other", None, None)], self.kinds("git -C ../other commit -m x"))
        self.assertEqual([("commit", "/work/repo", None, None)], self.kinds("A=1 B=2 git commit -m x"))
        self.assertEqual([("commit", "/work/repo", None, None)], self.kinds("git status && git commit -m y"))
        self.assertEqual([("push", "/work/repo", None, None)], self.kinds("git -c a=b push origin main"))
        self.assertEqual([("commit", "/abs", None, None)], self.kinds("git -C /abs commit -m x"))
        self.assertEqual(
            [("commit", "/work/repo", None, None), ("push", "/work/repo", None, None)],
            self.kinds("git commit -m x; git push"),
        )

    def test_commit_with_multiline_message(self):
        cmd = 'git commit -m "$(cat <<\'EOF\'\nfix: x\n\ngh pr create\nEOF\n)"'
        self.assertEqual([("commit", "/work/repo", None, None)], self.kinds(cmd))

    def test_gh(self):
        self.assertEqual([("pr_merge", "/work/repo", "o/r", "12")], self.kinds("gh pr merge 12 -R o/r"))
        self.assertEqual([("pr_merge", "/work/repo", "o/r", None)], self.kinds("gh pr merge --repo=o/r --squash 2>&1"))
        self.assertEqual([("pr_merge", "/work/repo", None, "7")], self.kinds('gh pr merge --body "x y" 7'))
        self.assertEqual([("pr_create", "/work/repo", "o/r", None)],
                         self.kinds('gh pr create --title "t" --repo o/r --draft'))
        self.assertEqual([], self.kinds("gh pr view 12"))
        self.assertEqual([], self.kinds("gh issue create"))

    def test_pr_url_from(self):
        self.assertEqual("https://github.com/o/r/pull/12",
                         events.pr_url_from("Creating...\nhttps://github.com/o/r/pull/12\n"))
        self.assertIsNone(events.pr_url_from("nothing"))

    def test_event_matches(self):
        proj = self.project("p")
        repo = self.repo("repo", origin="git@github.com:o/r.git")
        other = self.repo("other", origin="https://github.com/x/y.git")
        claim = {"repo_root": str(repo)}

        def ev(kind, d=None, slug=None):
            return events.Event(kind, str(d) if d else None, slug)

        self.assertTrue(events.event_matches(ev("commit", repo), claim, proj))
        self.assertFalse(events.event_matches(ev("commit", other), claim, proj))
        self.assertFalse(events.event_matches(ev("commit", other), {"repo_root": None}, proj))
        (proj / "sub").mkdir()
        self.assertTrue(events.event_matches(ev("commit", proj / "sub"), {}, proj))
        self.assertFalse(events.event_matches(ev("commit", proj / "missing"), {}, proj))
        # gh -R names the repo by slug, compared with the claim repo's origin
        self.assertTrue(events.event_matches(ev("pr_merge", other, "o/r"), claim, proj))
        self.assertFalse(events.event_matches(ev("pr_merge", repo, "x/y"), claim, proj))

    def test_event_matches_project_links_repository(self):
        repo = self.repo("repo", origin="git@github.com:o/r.git")
        for linked in (str(repo), "o/r", "https://github.com/o/r", "git@github.com:o/r.git"):
            proj = self.project("p" + str(abs(hash(linked))))
            data = self.read(proj)
            data["links"]["repository"] = linked
            dump(proj / ".pm-state.json", data)
            self.assertTrue(events.event_matches(events.Event("commit", str(repo)), {}, proj), linked)
        proj = self.project("unlinked")
        self.assertFalse(events.event_matches(events.Event("commit", str(repo)), {}, proj))


class TestDigest(Base):
    def test_empty_when_nothing_to_say(self):
        self.assertEqual("", digest.build("s", resolve.Resolution(), []))

    def test_project_lines(self):
        now = datetime.now(timezone.utc)
        history = [{"date": iso(now - timedelta(days=d)), "focus": "old"} for d in (30, 20, 10)]
        proj = self.project("p", ticket="SC-1", history=history, session={"started": iso(now), "focus": "now"})
        data = self.read(proj)
        data["links"]["pr"] = "https://x/pull/1"
        data["stats"]["last_activity"] = iso(now - timedelta(days=4))
        dump(proj / ".pm-state.json", data)
        text = digest.build("s", resolve.Resolution(proj), [])
        self.assertEqual(
            ["pm-flow: p (active) — session open", "Focus: now", "Links: ticket SC-1, pr https://x/pull/1",
             "Idle 4 d (usual gap 10 d)"],
            text.splitlines(),
        )

    def test_idle_omitted_with_fewer_than_three_entries(self):
        proj = self.project("p", history=[{"date": "2026-01-01T00:00:00Z"}, {"date": "2026-01-02T00:00:00Z"}])
        text = digest.build("s", resolve.Resolution(proj), [])
        self.assertEqual(["pm-flow: p (active) — session none"], text.splitlines())

    def test_attached_state(self):
        proj = self.project("p")
        self.new_claim("s1", self.fake_claude())
        self.new_claim("s2", self.fake_claude())
        sessions.bind("s1", proj, "f")
        sessions.bind("s2", proj, "f")
        self.assertIn("session attached", digest.build("s2", resolve.Resolution(proj), []))

    def test_errors_ambiguous_swept(self):
        a, b = self.project("a"), self.project("b")
        errors.record("test", ValueError("boom"))
        text = digest.build("s", resolve.Resolution(None, "r", [a, b]), ["x", "y"])
        self.assertEqual(["Hook errors (24h): 1", "Ambiguous project: a, b", "Swept: x, y"], text.splitlines())

    def test_length_cap(self):
        text = digest.build("s", resolve.Resolution(), [f"project-{i}" for i in range(800)])
        self.assertLessEqual(len(text), 2500)
        self.assertTrue(text.startswith("Swept: project-0"))


class TestErrorsAndPaths(Base):
    def test_record_and_count(self):
        errors.record("where", RuntimeError("x"))
        errors.record("where", RuntimeError("y"))
        old = {"t": "2020-01-01T00:00:00Z", "where": "w", "type": "E", "msg": "m"}
        with open(self.data / "errors.jsonl", "a") as f:
            f.write(json.dumps(old) + "\nnot json\n")
        self.assertEqual(2, errors.count_since(24))
        last = json.loads((self.data / "errors.jsonl").read_text().splitlines()[1])
        self.assertEqual(("where", "RuntimeError", "y"), (last["where"], last["type"], last["msg"]))

    def test_record_never_raises(self):
        with mock.patch.dict(os.environ, {"PM_FLOW_DATA": "/proc/nope/x"}):
            errors.record("w", ValueError("x"))
            self.assertEqual(0, errors.count_since())

    def test_paths(self):
        self.assertEqual(self.data, paths.data_dir())
        self.assertTrue(self.data.is_dir())
        self.assertEqual([self.root], paths.projects_roots())
        with mock.patch.dict(os.environ, {"PM_PROJECTS_ROOTS": f"/a{os.pathsep}/b"}):
            self.assertEqual([Path("/a"), Path("/b")], paths.projects_roots())
        os.environ.pop("PM_PROJECTS_ROOTS")
        self.assertEqual([self.tmp / "projects", self.tmp / "projects-work"], paths.projects_roots())
        os.environ.pop("PM_FLOW_DATA")
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.tmp / "xdg")}):
            self.assertEqual(self.tmp / "xdg" / "pm-flow", paths.data_dir())
        os.environ.pop("XDG_STATE_HOME", None)
        self.assertEqual(self.tmp / ".local" / "state" / "pm-flow", paths.data_dir())


class TestCli(Base):
    def pm(self, *args, sid=None, pid=None, expect=0):
        env = {k: v for k, v in os.environ.items() if k not in SCRUBBED}
        if sid:
            env["CLAUDE_CODE_SESSION_ID"] = sid
        if pid:
            env["CLAUDE_PID"] = str(pid)
        p = subprocess.run([str(PM), *args], env=env, capture_output=True, text=True, cwd=self.tmp)
        self.assertEqual(expect, p.returncode, p.stderr)
        return p.stdout

    def test_resolve(self):
        proj = self.project("p")
        out = json.loads(self.pm("resolve", str(proj), "--json"))
        self.assertEqual(str(proj), out["project_dir"])
        self.assertIn(f"project: {proj}", self.pm("resolve", str(proj)))
        self.assertIn("project: none", self.pm("resolve", str(self.tmp)))

    def test_digest(self):
        proj = self.project("p")
        self.assertIn("pm-flow: p (active) — session none", self.pm("digest", str(proj)))
        self.assertEqual("", self.pm("digest", str(self.tmp)))

    def test_session_start_and_end_with_session_id(self):
        proj = self.project("p")
        pa, pb = self.fake_claude(), self.fake_claude()
        out = self.pm("session-start", str(proj), "--focus", "work", sid="A", pid=pa)
        self.assertEqual(
            ["PM_PROJECT_NAME=p", f"PM_PROJECT_DIR={proj}", "PM_SESSION_ACTIVE=true", "PM_TOTAL_SESSIONS=2",
             f"PM_LAST_ACTIVITY={self.read(proj)['stats']['last_activity']}", "PM_STATUS=active",
             "PM_SESSION_FOCUS=work"],
            out.splitlines(),
        )
        self.assertEqual(str(proj), sessions.get_claim("A")["bound"])
        self.assertEqual(pa, sessions.get_claim("A")["claude_pid"])

        out = self.pm("session-start", str(proj), "--focus", "other", sid="B", pid=pb)
        self.assertIn("PM_TOTAL_SESSIONS=2", out)  # attached: no new session counted
        self.assertIn("PM_SESSION_FOCUS=work", out)

        self.assertEqual("Detached; 1 session(s) still attached\n", self.pm("session-end", str(proj), sid="B"))
        self.assertIsNotNone(self.read(proj)["current_session"])
        out = self.pm("session-end", str(proj), "--summary", "wrapped", sid="A")
        self.assertRegex(out, r"^Session ended: \d+ min \| 0 commits \| 0 todos completed\n$")
        data = self.read(proj)
        self.assertIsNone(data["current_session"])
        self.assertEqual(["wrapped"], [h["summary"] for h in data["sessions_history"]])

    def test_session_start_already_bound_updates_focus(self):
        proj = self.project("p")
        pid = self.fake_claude()
        self.pm("session-start", str(proj), "--focus", "(auto) first", sid="A", pid=pid)
        out = self.pm("session-start", str(proj), "--focus", "real focus", sid="A", pid=pid)
        self.assertIn("PM_SESSION_FOCUS=real focus", out)
        data = self.read(proj)
        self.assertEqual("real focus", data["current_session"]["focus"])
        self.assertEqual(2, data["stats"]["total_sessions"])  # fixture starts at 1; no new session

    def test_session_start_attached_keeps_shared_focus(self):
        proj = self.project("p")
        self.pm("session-start", str(proj), "--focus", "owner focus", sid="A", pid=self.fake_claude())
        self.pm("session-start", str(proj), "--focus", "joiner focus", sid="B", pid=self.fake_claude())
        self.assertEqual("owner focus", self.read(proj)["current_session"]["focus"])

    def test_session_end_of_unbound_project_uses_legacy(self):
        proj = self.project("p", session={"started": iso(datetime.now(timezone.utc)), "focus": "f",
                                          "completed_todos": 0, "commits": 0, "decisions": []})
        self.new_claim("A", self.fake_claude())
        out = self.pm("session-end", str(proj), "--commits", "2", sid="A")
        self.assertRegex(out, r"2 commits")
        self.assertEqual(2, self.read(proj)["sessions_history"][0]["commits"])

    def test_without_session_id_touches_no_plugin_data(self):
        proj = self.project("p")
        self.pm("session-start", str(proj), "--focus", "f")
        self.pm("session-end", str(proj))
        self.assertFalse(self.data.exists() and any(self.data.iterdir()))
        self.assertEqual(1, len(self.read(proj)["sessions_history"]))

    def test_sweep_and_claims(self):
        proj = self.project("p")
        self.new_claim("dead", self.dead_pid(), cwd="/some/dir")
        sessions.bind("dead", proj, "f")
        self.assertIn("dead  pid=", self.pm("claims"))
        self.assertIn("bound=" + str(proj), self.pm("claims"))
        self.assertEqual("Would sweep 1 project(s)\n  p\n", self.pm("sweep", "--dry-run"))
        self.assertIsNotNone(self.read(proj)["current_session"])
        self.assertEqual("Swept 1 project(s)\n  p\n", self.pm("sweep"))
        self.assertIsNone(self.read(proj)["current_session"])
        self.assertEqual("", self.pm("claims"))


if __name__ == "__main__":
    unittest.main()
