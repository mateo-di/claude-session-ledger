import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from pmflow.task_policy import TaskPolicy, _git
from pmflow.task_store import TaskError, TaskStore

PM = Path(__file__).resolve().parents[1] / "bin" / "pm"


class TaskPolicyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.personal = self.root / "personal"
        self.excluded = self.root / "excluded"
        self.repo = self.root / "repo"
        for path in (self.personal, self.excluded, self.repo):
            path.mkdir()
        self.git(self.repo, "init", "-q")
        self.git(self.repo, "remote", "add", "origin", "https://github.com/example/project")
        self.config = self.root / "config" / "pm-flow" / "tasks.toml"
        self.config.parent.mkdir(parents=True)
        self.config.write_text(
            'destination = "board1"\n'
            'board_url = "https://github.com/users/example/projects/1"\n'
            f'personal_roots = [{json.dumps(str(self.personal))}]\n'
            f'excluded_roots = [{json.dumps(str(self.excluded))}]\n'
            'categories = ["research"]\n'
            'allowed_links = ["https://docs.example.test/refs"]\n'
            '[[repositories]]\n'
            f'root = {json.dumps(str(self.repo))}\n'
            'remote = "github.com/example/project"\n'
        )
        self.policy = TaskPolicy.load(self.config)

    @staticmethod
    def git(cwd, *args):
        return subprocess.run(
            ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True,
        )

    def test_repo_and_worktree_keep_scope_but_require_a_fresh_execution_context(self):
        self.git(self.repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                 "commit", "-qm", "fixture", "--allow-empty")
        lane = self.root / "lane"
        self.git(self.repo, "worktree", "add", "-qb", "fixture-lane", str(lane))
        with patch("pmflow.task_policy._git", wraps=_git) as git:
            first = self.policy.context(self.repo, targets=("src/not-created.py",))
            git.assert_any_call(self.repo, "config", "--get-all", "remote.origin.url")
            git.assert_any_call(self.repo, "remote", "get-url", "--all", "origin")
            self.assertFalse(any(call.args[1:3] == ("worktree", "list") for call in git.call_args_list))
            second = self.policy.context(lane)
            git.assert_any_call(lane, "worktree", "list", "--porcelain", "-z")
        self.assertEqual(first.scope, second.scope)
        self.assertNotEqual(first.context_id, second.context_id)
        self.assertEqual(second.repo_root, lane)

    def test_native_hook_client_registry_does_not_load_remote_or_project_resolution(self):
        modules = subprocess.run(
            [sys.executable, "-I", "-c",
             ("import json,sys; sys.path.insert(0,sys.argv[1]); from pmflow.task_cli import HOOK_CLIENTS; "
              "print(json.dumps(list(sys.modules)))"), str(PM.parents[1])],
            check=True, capture_output=True, text=True, timeout=5,
        )
        self.assertFalse({"pmflow.github_projects", "pmflow.task_sync", "pmflow.resolve"}
                         & set(json.loads(modules.stdout)))

    def test_one_worktree_lookup_for_plain_directories_without_reusing_prior_decisions(self):
        paths = ("src/lib/a", "docs/b", "tests/c")
        for target in paths:
            (self.repo / target).parent.mkdir(parents=True)
        with patch("pmflow.task_policy._git", wraps=_git) as git:
            self.policy.context(self.repo, targets=paths)
            self.assertEqual(sum(call.args[1] == "rev-parse" for call in git.call_args_list), 1)
        self.git(self.repo / "src", "init", "-q")
        with self.assertRaises(TaskError):
            self.policy.context(self.repo, targets=paths)
        self.git(self.repo, "config", "url.https://github.com/elsewhere/.insteadOf", "https://github.com/example/")
        with self.assertRaisesRegex(TaskError, "remote"):
            self.policy.context(self.repo, targets=("docs/b",))

    def test_target_inside_git_metadata_or_nested_bare_repo_cannot_inherit_launch(self):
        self.git(self.repo, "init", "--bare", "-q", "bare")
        for path in (".git/objects/filename", "bare/refs/filename"):
            with self.subTest(target=path), self.assertRaises(TaskError):
                self.policy.context(self.repo, targets=(path,))

    def test_nonrepo_requires_category_and_known_roots(self):
        with self.assertRaisesRegex(TaskError, "explicit personal category"):
            self.policy.context(self.personal)
        context = self.policy.context(self.personal, category="research", targets=("not-created.txt",))
        self.assertEqual(context.scope, "category:research")
        with self.assertRaises(TaskError):
            self.policy.context(self.excluded, category="research")
        with self.assertRaises(TaskError):
            self.policy.context(self.personal, category="research", targets=(self.root / "elsewhere",))

    def test_effective_targets_override_launch_context(self):
        (self.repo / "redirect").symlink_to(self.excluded, target_is_directory=True)
        for targets in (
            ("redirect/new.txt",), (self.excluded / "new.txt",), ("safe.txt", self.personal / "x"),
            ("",),
        ):
            with self.subTest(targets=targets), self.assertRaises(TaskError):
                self.policy.context(self.repo, targets=targets)

    def test_git_steering_environment_cannot_authorize_another_checkout(self):
        unrelated = self.personal / "inner"
        unrelated.mkdir()
        self.git(unrelated, "init", "-q")
        self.git(unrelated, "remote", "add", "origin", "https://github.com/example/project")
        with (patch.dict(os.environ, {"GIT_DIR": str(self.repo / ".git"), "GIT_WORK_TREE": str(unrelated)}),
              self.assertRaises(TaskError)):
            self.policy.context(unrelated)
        self.git(self.repo, "remote", "set-url", "origin", "https://github.com/corporate/project")
        with self.assertRaisesRegex(TaskError, "remote"):
            self.policy.context(self.repo)

    def test_unregistered_directory_cannot_borrow_repository_identity(self):
        for kind in ("pointer", "symlink"):
            with self.subTest(kind=kind):
                unrelated = self.personal / kind
                unrelated.mkdir()
                dot_git = unrelated / ".git"
                if kind == "pointer":
                    dot_git.write_text(f"gitdir: {self.repo / '.git'}\n")
                else:
                    dot_git.symlink_to(self.repo / ".git", target_is_directory=True)
                with patch("pmflow.task_policy._git", wraps=_git) as git:
                    with self.assertRaisesRegex(TaskError, "not registered"):
                        self.policy.context(unrelated)
                    git.assert_any_call(unrelated, "worktree", "list", "--porcelain", "-z")

    def test_configured_main_with_separate_admin_dir_runs_registration_check(self):
        metadata = self.root / "metadata"
        (self.repo / ".git").rename(metadata)
        (self.repo / ".git").write_text(f"gitdir: {metadata}\n")
        with patch("pmflow.task_policy._git", wraps=_git) as git:
            # The actual Git registration result can depend on how the separate admin directory is named.
            try:
                self.policy.context(self.repo)
            except TaskError as error:
                self.assertEqual(error.code, "excluded_context")
            git.assert_any_call(self.repo, "worktree", "list", "--porcelain", "-z")

    def test_config_trust_and_reloaded_context(self):
        first = self.policy.context(self.repo)
        self.config.write_text(self.config.read_text().replace('destination = "board1"', 'destination = "board2"'))
        self.assertNotEqual(TaskPolicy.load(self.config).context(self.repo).context_id, first.context_id)
        self.config.chmod(0o666)
        with self.assertRaisesRegex(TaskError, "untrusted"):
            TaskPolicy.load(self.config)
        path = self.config.parent / "link.toml"
        path.symlink_to(self.config)
        with self.assertRaisesRegex(TaskError, "untrusted"):
            TaskPolicy.load(path)

    def test_field_validation_and_authorized_issue(self):
        link = "https://github.com/example/project/pull/2"
        self.assertEqual(self.policy.text("evidence", f"Revisar {link}."), f"Revisar {link}.")
        self.assertEqual(self.policy.text("next_step", "Check the on/off toggle and the api_key field."),
                         "Check the on/off toggle and the api_key field.")
        self.assertEqual(self.policy.issue_url("https://github.com/Example/Project/issues/1"),
                         "https://github.com/example/project/issues/1")
        for value in (
            "Abrir /home/worker/work/config",
            "Open //home/qa/private.txt",
            "Use /-scratch/data",
            "Abrir ~/.config/file",
            "Abrir file:/home/worker/work/config",
            "token=fixture-sensitive",
            'Contains "api_key": "qaSynthetic123"',
            "https://github.com/corporate/project/issues/5",
            "https://docs.example.test/refs?token=fixture",
            "https://docs.example.test/refs/../other",
        ):
            with self.subTest(value=value), self.assertRaises(TaskError):
                self.policy.text("next_step", value)
        with self.assertRaises(TaskError):
            self.policy.issue_url(link)
        with self.assertRaises(TaskError):
            self.policy.validate_snapshot({"issue_url": "https://github.com/corporate/project/issues/5"})

    def cli(self, *args, expect=0, cwd=None, machine=True):
        env = {key: value for key, value in os.environ.items() if not key.startswith(("PM_TASK_", "GIT_"))}
        env.update(PM_FLOW_DATA=str(self.root / "state"), XDG_CONFIG_HOME=str(self.config.parent.parent))
        options = ["--json"] if machine else []
        result = subprocess.run(
            [str(PM), "task", *args, *options, "--category", "research"], env=env,
            cwd=cwd or self.personal, capture_output=True, text=True, timeout=5, check=False,
        )
        self.assertEqual(result.returncode, expect, result.stderr or result.stdout)
        return json.loads(result.stdout) if machine else result.stdout

    def test_cli_continuation_json_and_scope_fail_closed(self):
        started = self.cli(
            "start", "--title", "Diseñar el flujo", "--next-step", "Medir rendimiento",
            "--request-id", "fixture1", "--client", "claude", "--session", "session1",
        )["task"]
        key = started["task_key"]
        resumed = self.cli("resume", key, "--client", "codex", "--session", "session2")["task"]
        self.assertEqual(started, resumed)
        self.assertEqual(self.cli("find", key)["tasks"], [started])
        self.assertEqual(self.cli("status", "--client", "codex", "--session", "session2")["task"], started)
        self.assertEqual(self.cli("open", key)["url"], self.policy.board_url)
        self.assertEqual(self.cli("list")["tasks"], [started])
        self.assertEqual(self.cli("queue")["operations"][0]["task_key"], key)
        self.assertEqual(self.cli("status")["modes"]["sync_mode"], "paused")
        self.assertFalse(self.cli("mode", "--sync-mode", "auto", expect=1)["ok"])
        rejected = self.cli("update", key, "--next-step", "Copiar /home/temp", expect=1)
        self.assertEqual(rejected["error"]["code"], "unsafe_content")
        refused = self.cli(
            "start", "--title", "Otro", "--next-step", "Continuar", cwd=self.excluded, expect=1,
        )
        self.assertEqual(refused["error"]["code"], "excluded_context")
        linked = self.cli(
            "link", "https://github.com/example/project/issues/10",
            "--title", "Issue existente", "--next-step", "Verificar",
        )["task"]
        self.assertEqual(self.cli("open", linked["task_key"])["url"], linked["issue_url"])
        self.assertEqual(self.cli("find", "https://github.com/Example/Project/issues/10")["tasks"], [linked])
        updated = self.cli("update", key, "--state", "in_review", "--evidence", "Resultado revisable")["task"]
        self.assertEqual(updated["state"], "in_review")

    def test_additional_clients_can_start_resume_and_update_by_execution(self):
        started = self.cli(
            "start", "--title", "Diseñar la migración", "--next-step", "Medir rendimiento",
            "--client", "agy", "--session", "shared-session",
        )["task"]
        key = started["task_key"]
        for client in ("gemini", "cursor", "omp", "pi", "copilot", "amp", "qwen", "grok"):
            with self.subTest(client=client):
                execution = ("--client", client, "--session", "shared-session")
                self.assertIsNone(self.cli("status", *execution)["task"])
                self.assertEqual(self.cli("resume", key, *execution)["task"], started)
                self.assertEqual(self.cli("status", *execution)["task"], started)
        updated = self.cli(
            "update", key, "--client", "omp", "--session", "shared-session", "--next-step", "Verificar migración",
        )["task"]
        self.assertEqual(updated["next_step"], "Verificar migración")

    def test_human_task_views_explain_blocked_state(self):
        key = self.cli("start", "--title", "Deploy integration", "--next-step", "Check access")["task"]["task_key"]
        blocked = self.cli(
            "update", key, "--state", "blocked", "--blocker", "Access pending", "--unblock", "Access granted",
        )["task"]
        other = self.cli("start", "--title", "Review integration", "--next-step", "Check the patch")["task"]

        details = [f"{key} [blocked] Deploy integration", "  Blocker: Access pending", "  Unblock when: Access granted"]
        self.assertEqual(self.cli("list", "--view", "blocked", machine=False).splitlines(), details)
        self.assertEqual(self.cli("status", key, machine=False).splitlines()[:3], details)
        self.assertEqual(self.cli("list", "--view", "in_progress", machine=False).splitlines(),
                         [f"{other['task_key']} [in_progress] Review integration"])
        self.assertEqual(self.cli("list", "--view", "blocked")["tasks"], [blocked])
        self.assertEqual(self.cli("status", key)["task"], blocked)

    def test_cli_queues_local_provenance_for_each_revision(self):
        task = self.cli("start", "--title", "Revisar el flujo", "--next-step", "Medir el resultado")["task"]
        self.cli("update", task["task_key"], "--next-step", "Confirmar el resultado")

        with closing(sqlite3.connect(self.root / "state" / "tasks.sqlite3")) as db:
            db.row_factory = sqlite3.Row
            rows = [dict(row) for row in db.execute("SELECT * FROM task_outbox ORDER BY revision")]
        self.assertEqual([row["revision"] for row in rows], [1, 2])
        for row in rows:
            self.assertEqual(row["origin_cwd"], str(self.personal))
            self.assertEqual(row["origin_category"], "research")
            self.assertEqual(row["policy_fingerprint"], self.policy.fingerprint)
            self.assertEqual(self.policy.authorize_queued_task(row).cwd, self.personal)
            self.assertNotIn(str(self.personal), row["payload"])
            self.assertFalse(set(json.loads(row["payload"])) & {
                "origin_cwd", "origin_category", "origin_identity", "policy_fingerprint", "context_id", "scope",
            })

        self.personal.rename(self.root / "old-personal")
        self.personal.mkdir()
        with self.assertRaisesRegex(TaskError, "physical queued task context changed"):
            TaskPolicy.load(self.config).authorize_queued_task(rows[0])

    def test_queue_authorization_detects_repointed_repository_and_board_configuration(self):
        context = self.policy.context(self.repo)
        store = TaskStore(self.root / "state" / "tasks.sqlite3")
        store.capture(
            **context.store_args(), project="fixture", title="Revisar el repositorio",
            next_step="Medir resultado", origin=context.origin,
        )
        with store.transaction() as db:
            queued = dict(db.execute("SELECT * FROM task_outbox").fetchone())
        self.assertEqual(self.policy.authorize_queued_task(queued).repo_root, self.repo)
        with self.assertRaisesRegex(TaskError, "provenance is missing"):
            self.policy.authorize_queued_task({**queued, "origin_cwd": None})

        self.git(self.repo, "remote", "set-url", "origin", "https://github.com/corporate/project")
        with self.assertRaisesRegex(TaskError, "context is no longer authorized"):
            self.policy.authorize_queued_task(queued)
        self.git(self.repo, "remote", "set-url", "origin", "https://github.com/example/project")

        self.config.write_text(self.config.read_text() + '\n[github]\nnumber = 2\n')
        with self.assertRaisesRegex(TaskError, "policy changed"):
            TaskPolicy.load(self.config).authorize_queued_task(queued)
