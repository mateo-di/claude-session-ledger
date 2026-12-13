import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pmflow import state  # noqa: E402

# A developer's real Claude settings must not reach a test, in this process or in a child.
for _key in [k for k in os.environ if k == "CLAUDE_CONFIG_DIR" or k.startswith("CLAUDE_PLUGIN_OPTION_")]:
    del os.environ[_key]

# Frozen copy of the pre-plugin scaffold script, the reference the `pm` CLI is compared against.
ORIGINAL = ROOT / "tests" / "fixtures" / "pm-scaffold-original.py"
PM = ROOT / "bin" / "pm"
TEMPLATES = ROOT / "templates"
WORKER = ROOT / "tests" / "_worker.py"

TS_RE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def dump(path, data):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def v3_state(name, session=None, commits=0):
    return {
        "version": "3.0",
        "project_id": name,
        "bm_project": "personal",
        "created": "2026-01-01T00:00:00Z",
        "current_session": session,
        "sessions_history": [],
        "stats": {
            "total_sessions": 1,
            "total_time_minutes": 5,
            "total_commits": commits,
            "last_activity": "2026-01-02T00:00:00Z",
            "completion_percentage": 0,
            "goals_completed": 0,
            "goals_total": 0,
        },
        "health": {"status": "active", "blockers": []},
        "links": {"repository": None, "branch": None, "ticket": None, "pr": None},
        "custom": {},
    }


def build_fixture(home, started):
    """Same content for every home. `started` is the active session start."""
    projects = home / "projects"
    work = home / "projects-work"
    for name in ("alpha", "beta", "gamma", "legacy", "bare", "emptydir"):
        (projects / name).mkdir(parents=True)
    (work / "workproj").mkdir(parents=True)

    files = ["README.md", "workplan.md", "implementation-log.md", "testing-plan.md"]
    for name, session in (
        ("alpha", {"started": started, "focus": "alpha focus ñ", "completed_todos": 0,
                   "commits": 0, "decisions": []}),
        ("beta", None),
    ):
        dump(projects / name / ".pm-state.json", v3_state(name, session))
        for f in files:
            (projects / name / f).write_text(f"# {name} {f}\n\nreal content\n")

    # gamma: state only, so scaffold creates the four markdown files.
    dump(projects / "gamma" / ".pm-state.json", v3_state("gamma"))

    # legacy: v2.0 shape for migrate.
    dump(projects / "legacy" / ".pm-state.json", {
        "version": "2.0",
        "project_id": "legacy",
        "created": "2025-05-05T10:00:00Z",
        "session": {"active": True, "started": "2025-05-05T10:00:00Z", "focus": "old"},
        "related": {"repo": "org/repo", "branch": "b", "ticket": "sc-1", "path": "/x"},
        "pr": {"number": 7},
        "weird": "ünï",
        "health": {"status": "stale", "last_activity": "2025-06-01T00:00:00Z"},
    })

    # bare: no state file at all.
    (projects / "bare" / "notes.txt").write_text("hi\n")

    # workproj: scaffolded under the work root, with unfilled placeholders to trim.
    dump(work / "workproj" / ".pm-state.json", v3_state("workproj"))
    (work / "workproj" / "README.md").write_text(
        "# {{PROJECT_NAME}}\n\n## Goals\n\n{{GOALS}}\n\n## Real\n\nkept\n"
    )


class Pair:
    """Two hermetic HOMEs with identical fixtures: one for the original, one for bin/pm."""

    def __init__(self, tmp, started, extra=None):
        self.homes = {}
        for label in ("orig", "new"):
            home = Path(tmp) / label
            home.mkdir()
            shutil.copytree(TEMPLATES, home / ".claude" / "templates")
            build_fixture(home, started)
            if extra:
                extra(home)
            self.homes[label] = home

    def run(self, label, args, cmd=None):
        home = self.homes[label]
        assert str(home).startswith(tempfile.gettempdir()), "refusing to run outside a temp HOME"
        if cmd is None:
            cmd = [sys.executable, str(ORIGINAL)] if label == "orig" else [str(PM)]
        argv = [a.replace("{HOME}", str(home)) for a in args]
        env = {"HOME": str(home), "PATH": os.environ["PATH"], "LANG": "C.UTF-8"}
        p = subprocess.run(cmd + argv, env=env, capture_output=True, text=True, cwd=home)
        return p

    def norm(self, label, text):
        return TS_RE.sub("<TS>", text.replace(str(self.homes[label]), "<HOME>"))

    def snapshot(self, label):
        home = self.homes[label]
        out = {}
        for path in sorted(home.rglob("*")):
            rel = path.relative_to(home)
            if rel.parts[0] == ".claude" or not path.is_file():
                continue
            out[str(rel)] = self.norm(label, path.read_text())
        return out


class ParityBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        # Half a minute of margin so both runs land in the same elapsed minute.
        started = iso(datetime.now(timezone.utc) - timedelta(minutes=30, seconds=30))
        self.pair = Pair(self._tmp.name, started)

    def check(self, *commands, expect_exit=None):
        """Run each command on both homes; assert identical stdout, exit code and files."""
        for args in commands:
            a = self.pair.run("orig", args)
            b = self.pair.run("new", args)
            self.assertEqual(a.returncode, b.returncode, (args, a.stderr, b.stderr))
            if expect_exit is not None:
                self.assertEqual(b.returncode, expect_exit, (args, b.stderr))
            self.assertEqual(self.pair.norm("orig", a.stdout), self.pair.norm("new", b.stdout), args)
        self.assertEqual(self.pair.snapshot("orig"), self.pair.snapshot("new"))


class TestParity(ParityBase):
    def test_audit(self):
        self.check(["audit"], expect_exit=0)

    def test_audit_json(self):
        self.check(["audit", "--json"], expect_exit=0)

    def test_audit_dirs(self):
        self.check(["audit", "--dirs", "{HOME}/projects"], expect_exit=0)

    def test_scaffold_dry_run(self):
        self.check(["scaffold", "--dry-run"], expect_exit=0)

    def test_scaffold(self):
        self.check(["scaffold"], expect_exit=0)

    def test_scaffold_only(self):
        self.check(["scaffold", "--only", "gamma"], expect_exit=0)

    def test_migrate_dry_run(self):
        self.check(["migrate", "--dry-run"], expect_exit=0)

    def test_migrate(self):
        self.check(["migrate"], expect_exit=0)

    def test_trim_dry_run(self):
        self.check(["trim", "--dry-run"], expect_exit=0)

    def test_trim(self):
        self.check(["scaffold"], ["trim"], expect_exit=0)

    def test_full_dry_run(self):
        self.check(["full", "--dry-run"], expect_exit=0)

    def test_full(self):
        self.check(["full"], expect_exit=0)

    def test_session_start_fresh(self):
        self.check(["session-start", "{HOME}/projects/beta", "--focus", "do things ñ"], expect_exit=0)

    def test_session_start_no_focus(self):
        self.check(["session-start", "{HOME}/projects/beta"], expect_exit=0)

    def test_session_start_autoclose_zero_commits(self):
        # alpha has an active session with 0 commits: auto-close output and stats are identical.
        self.check(["session-start", "{HOME}/projects/alpha", "--focus", "next"], expect_exit=0)

    def test_session_end(self):
        self.check(
            ["session-end", "{HOME}/projects/alpha", "--summary", "done ñ", "--commits", "3", "--todos", "2"],
            expect_exit=0,
        )

    def test_session_end_defaults(self):
        self.check(["session-end", "{HOME}/projects/alpha"], expect_exit=0)

    def test_session_end_no_active_session(self):
        self.check(["session-end", "{HOME}/projects/beta"], expect_exit=0)

    def test_session_lifecycle(self):
        self.check(
            ["session-start", "{HOME}/projects/beta", "--focus", "x"],
            ["session-end", "{HOME}/projects/beta", "--summary", "s", "--commits", "1"],
            expect_exit=0,
        )

    def test_update_links(self):
        self.check(
            ["update-links", "{HOME}/projects/beta", "--ticket", "sc-1", "--branch", "b", "--pr", "u",
             "--repository", "o/r"],
            ["update-links", "{HOME}/projects/beta", "--branch", ""],
            expect_exit=0,
        )

    def test_update_links_nothing(self):
        self.check(["update-links", "{HOME}/projects/beta"], expect_exit=0)

    def test_update_health(self):
        self.check(
            ["update-health", "{HOME}/projects/beta", "--status", "blocked", "--completion", "150",
             "--blocker", "waiting ñ"],
            ["update-health", "{HOME}/projects/beta", "--clear-blockers", "--completion", "-5"],
            expect_exit=0,
        )

    def test_update_health_nothing(self):
        self.check(["update-health", "{HOME}/projects/beta"], expect_exit=0)

    def test_update_health_invalid_status(self):
        self.check(["update-health", "{HOME}/projects/beta", "--status", "nope"], expect_exit=1)

    def test_missing_state_file(self):
        for sub in ("session-start", "session-end", "update-links", "update-health"):
            self.check([sub, "{HOME}/projects/bare"], expect_exit=1)

    def test_no_subcommand(self):
        self.check([], expect_exit=2)


class TestDocumentedChanges(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        started = iso(datetime.now(timezone.utc) - timedelta(minutes=30, seconds=30))
        self.started = started

    def test_oncall_and_templates_are_not_projects(self):
        def extra(home):
            for name in ("oncall", "_templates"):
                (home / "projects" / name / "sub").mkdir(parents=True)

        pair = Pair(self._tmp.name, self.started, extra)
        names_new = {a["name"] for a in json.loads(pair.run("new", ["audit", "--json"]).stdout)}
        names_orig = {a["name"] for a in json.loads(pair.run("orig", ["audit", "--json"]).stdout)}
        self.assertNotIn("oncall", names_new)
        self.assertNotIn("_templates", names_new)
        self.assertEqual({"oncall", "_templates"}, names_orig - names_new)
        # scaffold must not create files inside them either
        pair.run("new", ["scaffold"])
        self.assertEqual([], list((pair.homes["new"] / "projects" / "oncall").glob("*.md")))
        self.assertEqual([], list((pair.homes["new"] / "projects" / "_templates").glob("*.md")))

    def test_scaffold_falls_back_to_bundled_templates(self):
        pair = Pair(self._tmp.name, self.started)
        shutil.rmtree(pair.homes["new"] / ".claude" / "templates")
        (pair.homes["new"] / ".claude" / "templates").mkdir()
        for label in ("orig", "new"):
            self.assertEqual(0, pair.run(label, ["scaffold"]).returncode)
        for name in ("README.md", "workplan.md", "implementation-log.md", "testing-plan.md"):
            self.assertEqual(
                (pair.homes["orig"] / "projects" / "gamma" / name).read_text(),
                (pair.homes["new"] / "projects" / "gamma" / name).read_text(),
            )

    def test_autoclose_counts_commits(self):
        def extra(home):
            path = home / "projects" / "alpha" / ".pm-state.json"
            data = json.loads(path.read_text())
            data["current_session"]["commits"] = 3
            dump(path, data)

        pair = Pair(self._tmp.name, self.started, extra)
        args = ["session-start", "{HOME}/projects/alpha", "--focus", "next"]
        for label in ("orig", "new"):
            self.assertEqual(0, pair.run(label, args).returncode)

        def stats(label):
            p = pair.homes[label] / "projects" / "alpha" / ".pm-state.json"
            return json.loads(p.read_text())["stats"]

        self.assertEqual(0, stats("orig")["total_commits"])
        self.assertEqual(3, stats("new")["total_commits"])
        self.assertEqual(stats("orig")["total_time_minutes"], stats("new")["total_time_minutes"])


class TestState(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.proj = Path(self._tmp.name)
        dump(self.proj / state.STATE_NAME, {"a": 1})

    def read(self):
        return json.loads((self.proj / state.STATE_NAME).read_text())

    def test_update_writes_and_leaves_no_temp_files(self):
        with state.update(self.proj) as data:
            data["a"] = 2
        self.assertEqual({"a": 2}, self.read())
        self.assertEqual({state.STATE_NAME}, {p.name for p in self.proj.iterdir()})

    def test_atomic_write_is_private_and_preserves_existing_permissions(self):
        path = self.proj / "heartbeat.json"
        state.write_json(path, {"a": 1})
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        path.chmod(0o640)
        state.write_json(path, {"a": 2})
        self.assertEqual(path.stat().st_mode & 0o777, 0o640)

    def test_temp_collision_does_not_follow_or_unlink_an_existing_symlink(self):
        victim = self.proj / "other"
        victim.write_text("untouched")
        collision = self.proj / f".pm-{bytes(16).hex()}.tmp"
        collision.symlink_to(victim)
        with patch("os.urandom", side_effect=[bytes(16), b"x" * 16]) as random_bytes:
            state.write_json(self.proj / state.STATE_NAME, {"a": 2})
        self.assertEqual(random_bytes.call_count, 2)
        random_bytes.assert_called_with(16)
        with patch("os.urandom", return_value=bytes(16)), self.assertRaises(FileExistsError):
            state.write_json(self.proj / state.STATE_NAME, {"a": 3})
        self.assertEqual({"a": 2}, self.read())
        self.assertTrue(collision.is_symlink())
        self.assertEqual("untouched", victim.read_text())

    def test_atomic_write_failure_keeps_original_and_removes_temp(self):
        for operation in ("fdopen", "fsync", "fchmod", "replace"):
            with (
                self.subTest(operation=operation),
                patch.object(os, operation, side_effect=OSError("failed")),
                self.assertRaisesRegex(OSError, "failed"),
            ):
                state.write_json(self.proj / state.STATE_NAME, {"a": 2})
            self.assertEqual({"a": 1}, self.read())
            self.assertEqual([state.STATE_NAME], [p.name for p in self.proj.iterdir()])

    def test_skip_does_not_write(self):
        with state.update(self.proj) as data:
            data["a"] = 2
            raise state.Skip
        self.assertEqual({"a": 1}, self.read())

    def test_exception_does_not_write(self):
        with self.assertRaises(RuntimeError):
            with state.update(self.proj) as data:
                data["a"] = 2
                raise RuntimeError
        self.assertEqual({"a": 1}, self.read())

    def test_format_matches_original_writer(self):
        state.write_json(self.proj / state.STATE_NAME, {"k": "ñ", "n": [1, {"x": None}]})
        expected = json.dumps({"k": "ñ", "n": [1, {"x": None}]}, indent=2, ensure_ascii=False) + "\n"
        self.assertEqual(expected, (self.proj / state.STATE_NAME).read_text())


class TestNoLockFile(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.proj = self.home / "projects" / "p"
        self.proj.mkdir(parents=True)
        dump(self.proj / state.STATE_NAME, v3_state("p"))

    def pm(self, *args):
        env = {"HOME": str(self.home), "PATH": os.environ["PATH"]}
        p = subprocess.run([str(PM), *args], env=env, capture_output=True, text=True)
        self.assertEqual(0, p.returncode, p.stderr)

    def test_writes_leave_only_the_state_file(self):
        self.pm("session-start", str(self.proj), "--focus", "f")
        self.pm("update-links", str(self.proj), "--ticket", "sc-1")
        self.pm("update-health", str(self.proj), "--blocker", "b")
        self.pm("session-end", str(self.proj))
        self.assertEqual([state.STATE_NAME], sorted(p.name for p in self.proj.iterdir()))


class TestMigrateUnderLock(unittest.TestCase):
    def migrate(self, data):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        project = root / "projects" / "old"
        project.mkdir(parents=True)
        path = project / state.STATE_NAME
        dump(path, data)
        env = {"HOME": str(root), "PATH": os.environ["PATH"]}

        def run(*args):
            subprocess.run([str(PM), "migrate", *args], env=env, check=True, capture_output=True)
            return path.read_bytes()

        self.assertEqual(path.read_bytes(), run("--dry-run"))
        first = run()
        self.assertEqual(first, run())
        return json.loads(first)

    def test_v1_nested_metadata_and_active_session_are_kept(self):
        old = {
            "version": "1.0", "stats": {"tests_total": 98, "last_activity": "2026-12-10"},
            "health": {"days_since_activity": 4, "last_activity": "2026-12-06"},
            "links": {"release": "v2", "github": {"repo": "example"}, "worktree": "other"},
            "current_session": {"started": "2026-12-10", "commits": [{"sha": "a"}]},
            "sessions_history": [{"duration_minutes": 31}],
        }
        migrated = self.migrate(old)
        self.assertEqual("3.0", migrated["version"])
        for name in ("stats", "health", "links"):
            self.assertEqual(old[name], {key: migrated[name][key] for key in old[name]})
        for name in ("current_session", "sessions_history"):
            self.assertEqual(old[name], migrated[name])

    def test_unversioned_custom_conflicts_and_related_extras(self):
        old = {
            "custom": {"x": 1, "legacy_x": 2, "pr": "prior", "metadata": {"a": 3}},
            "x": 3, "pr": {"number": 2}, "links": {"pr": {"number": 4}, "branch": "b"},
            "metadata": {"a": 4}, "related": {"branch": "other", "extra": "x"},
            "session": {"active": True, "started": "2026-12-10", "commits": 4, "extra": 5},
        }
        migrated = self.migrate(old)
        custom = migrated["custom"]
        self.assertEqual(old["custom"], {key: custom[key] for key in old["custom"]})
        for value in (3, {"number": 2}, {"number": 4}, {"a": 4}, old["related"]):
            self.assertIn(value, custom.values())
        self.assertEqual("b", migrated["links"]["branch"])
        self.assertEqual(4, migrated["current_session"]["commits"])
        self.assertEqual(5, migrated["current_session"]["extra"])

    def test_collisions_preserve_distinct_nested_json_types(self):
        migrated = self.migrate({
            "custom": {"metadata": {"actual": False}, "copy": {"a": 1, "b": 2}},
            "metadata": {"actual": 0}, "copy": {"b": 2, "a": 1},
            "links": {"ticket": [True], "pr": False}, "related": {"ticket": [1]}, "pr": 0,
        })
        custom = migrated["custom"]
        self.assertIs(custom["metadata"]["actual"], False)
        self.assertIs(type(custom["legacy_metadata"]["actual"]), int)
        self.assertEqual(0, custom["legacy_metadata"]["actual"])
        self.assertNotIn("legacy_copy", custom)
        self.assertIs(migrated["links"]["ticket"][0], True)
        self.assertIs(type(custom["related"]["ticket"][0]), int)
        self.assertIs(custom["legacy_pr"], False)
        self.assertIs(type(custom["pr"]), int)

    def test_inactive_session_is_retained_and_future_version_is_untouched(self):
        session = {"active": False, "focus": "finished"}
        migrated = self.migrate({"version": "2.0", "session": session})
        self.assertIsNone(migrated["current_session"])
        self.assertEqual(session, migrated["custom"]["session"])
        future = {"version": "4.0", "links": {"x": 3}}
        self.assertEqual(future, self.migrate(future))

    def test_concurrent_change_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            proj = home / "projects" / "legacy"
            proj.mkdir(parents=True)
            dump(proj / state.STATE_NAME, {"version": "2.0", "project_id": "legacy", "created": "2025-01-01T00:00:00Z"})
            env = {"HOME": str(home), "PATH": os.environ["PATH"]}
            with state.lock(proj):
                p = subprocess.Popen(
                    [str(PM), "migrate", "--dirs", str(home / "projects")],
                    env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                time.sleep(0.5)  # migrate is now blocked on the lock
                self.assertIsNone(p.poll())
                data = json.loads((proj / state.STATE_NAME).read_text())
                data["added_while_locked"] = "yes"
                state.write_json(proj / state.STATE_NAME, data)
            out, err = p.communicate()
            self.assertEqual(0, p.returncode, err)
            result = json.loads((proj / state.STATE_NAME).read_text())
            self.assertEqual("3.0", result["version"])
            self.assertEqual("yes", result["custom"]["added_while_locked"])


class TestConcurrency(unittest.TestCase):
    PROCS = 8
    EACH = 25

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.proj = Path(self._tmp.name)
        dump(self.proj / state.STATE_NAME, v3_state("c"))

    def poll_reader(self, stop, errors, counts):
        path = self.proj / state.STATE_NAME
        while not stop.is_set():
            try:
                json.loads(path.read_text())
                counts.append(1)
            except Exception as e:  # any failure means a torn or missing file
                errors.append(repr(e))

    def run_workers(self, cmds):
        stop, errors, counts = threading.Event(), [], []
        reader = threading.Thread(target=self.poll_reader, args=(stop, errors, counts))
        reader.start()
        try:
            clean_env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_PID")}
            procs = [subprocess.Popen(c, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=clean_env)
                     for c in cmds]
            results = []
            for p in procs:
                _, err = p.communicate()
                results.append((p.returncode, err))
        finally:
            stop.set()
            reader.join()
        for code, err in results:
            self.assertEqual(0, code, err)
        self.assertEqual([], errors)
        self.assertGreater(len(counts), 0)

    def test_locked_increments_total_exactly(self):
        cmds = [
            [sys.executable, "-I", str(WORKER), str(ROOT), str(self.proj), str(self.EACH)]
            for _ in range(self.PROCS)
        ]
        self.run_workers(cmds)
        data = json.loads((self.proj / state.STATE_NAME).read_text())
        self.assertEqual(self.PROCS * self.EACH, data["stats"]["counter"])

    def test_parallel_cli_writes_lose_nothing(self):
        home = self.proj / "home"
        home.mkdir()
        cmds = []
        for i in range(self.PROCS):
            cmds.append(["env", f"HOME={home}", str(PM), "update-health", str(self.proj), "--blocker", f"b{i}"])
        self.run_workers(cmds)
        data = json.loads((self.proj / state.STATE_NAME).read_text())
        self.assertEqual({f"b{i}" for i in range(self.PROCS)}, set(data["health"]["blockers"]))
        self.assertEqual(self.PROCS, len(data["health"]["blockers"]))


if __name__ == "__main__":
    unittest.main()
