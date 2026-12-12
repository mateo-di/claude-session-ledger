import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date
from pathlib import Path
from threading import Event

from pmflow.task_store import Execution, TaskError, TaskStore


class TaskStoreTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "tasks.sqlite3"
        self.today = date(2026, 12, 4)
        self.store = TaskStore(self.path, now=lambda: self.today)
        self.context = {
            "profile": "personal", "destination": "board", "scope": "repo-a",
            "context_id": "worktree-a",
        }
        self.parent = Execution("codex", "main", "main")
        self.worker = Execution("codex", "main", "worker")

    def capture(self, title="Investigar el cambio", **options):
        return self.store.capture(
            **self.context, project="fixtures", title=title, next_step="Revisar los casos",
            **options,
        )

    def test_identical_concurrent_requests_have_one_task_and_one_revision(self):
        def capture():
            return self.capture(request_id="request-1")

        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(capture)
            b = pool.submit(capture)
            first = a.result()
            second = b.result()
        self.assertEqual(first["task_key"], "PM-1")
        self.assertEqual(first["id"], second["id"])
        self.assertEqual([item["revision"] for item in self.store.queue("personal", "board")], [1])
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        with self.assertRaisesRegex(TaskError, "request ID"):
            self.capture("Otro resultado", request_id="request-1")

    def test_candidate_selection_and_distinct_objective(self):
        first = self.capture()
        with self.assertRaises(TaskError) as conflict:
            self.capture("INVESTIGAR el cambio")
        self.assertEqual(conflict.exception.code, "candidate_conflict")
        self.assertEqual(conflict.exception.details, [first["task_key"]])
        second = self.capture(distinct_from=[first["task_key"]], distinct_reason="Otra versión")
        self.assertEqual(second["task_key"], "PM-2")

    def test_late_worker_stays_bound_to_its_original_task(self):
        first = self.capture(execution=self.parent)
        self.store.inherit(self.worker, self.parent, **self.context)
        second = self.capture("Otro resultado", execution=self.parent)
        self.assertEqual(self.store.binding(self.worker, **self.context)["task_key"], first["task_key"])
        self.assertEqual(self.store.binding(self.parent, **self.context)["task_key"], second["task_key"])
        with self.assertRaisesRegex(TaskError, "frozen"):
            self.store.resume(second["task_key"], execution=self.worker, **self.context)
        other_context = {**self.context, "context_id": "worktree-b"}
        self.assertIsNone(self.store.binding(self.worker, **other_context))
        self.store.update(first["task_key"], execution=self.worker, changes={"next_step": "Volver a medir"}, **self.context)
        self.assertEqual(self.store.binding(self.parent, **self.context)["next_step"], second["next_step"])

    def test_replayed_start_cannot_restore_an_older_parent_binding(self):
        first = self.capture(execution=self.parent, request_id="original")
        second = self.capture("Otra tarea", execution=self.parent)
        self.assertEqual(self.capture(execution=self.parent, request_id="original")["id"], first["id"])
        self.assertEqual(self.store.binding(self.parent, **self.context)["id"], second["id"])
        new_execution = Execution("claude", "new", "new")
        self.capture(execution=new_execution, request_id="original")
        self.assertEqual(self.store.binding(new_execution, **self.context)["id"], first["id"])

    def test_hook_state_reads_mode_and_personal_binding_for_the_destination(self):
        self.assertEqual(self.store.hook_state("board", self.parent), ("observe", None))
        task = self.capture(execution=self.parent)
        self.store.inherit(self.worker, self.parent, **self.context)
        self.store.set_modes(destination="board", hook_mode="enforce")

        mode, binding = self.store.hook_state("board", self.worker)
        self.assertEqual(mode, "enforce")
        self.assertEqual(binding["id"], task["id"])
        self.assertEqual(binding["scope"], self.context["scope"])
        self.assertEqual(binding["context_id"], self.context["context_id"])
        self.assertEqual(binding["frozen"], 1)
        self.assertEqual(self.store.hook_state("different-board", self.worker), ("enforce", None))
        self.assertEqual(self.store.hook_state("board", None), ("enforce", None))
        self.assertEqual([item["revision"] for item in self.store.queue("personal", "board")], [1])

    def test_hook_state_without_destination_reads_the_binding_on_any_destination(self):
        task = self.capture(execution=self.parent)
        self.assertEqual(self.store.hook_state("different-board", self.parent), ("observe", None))
        mode, binding = self.store.hook_state(None, self.parent)
        self.assertEqual(
            (mode, binding["id"], binding["destination"], binding["project"], binding["context_id"]),
            ("observe", task["id"], "board", "fixtures", "worktree-a"),
        )
        self.assertEqual(self.store.hook_state(None, None), ("observe", None))

    def test_transitions_dates_and_retry(self):
        task = self.capture()
        key = task["task_key"]
        self.assertEqual(task["followup_on"], "2026-12-09")
        self.today = date(2026, 12, 9)
        self.assertEqual([row["task_key"] for row in self.store.list("personal", "board", view="followup")], [key])
        self.store.resume(key, **self.context)
        self.assertEqual(self.store.get("personal", "board", key)["followup_on"], "2026-12-09")
        with self.assertRaisesRegex(TaskError, "blocker"):
            self.store.update(key, changes={"state": "blocked"}, **self.context)
        blocked = self.store.update(
            key, changes={"state": "blocked", "blocker": "Falta acceso", "unblock": "Permiso confirmado"},
            request_id="block-1", **self.context,
        )
        self.today = date(2026, 12, 10)
        retry = self.store.update(
            key, changes={"state": "blocked", "blocker": "Falta acceso", "unblock": "Permiso confirmado"},
            request_id="block-1", **self.context,
        )
        self.assertEqual(retry["revision"], blocked["revision"])
        self.assertEqual(retry["progressed_on"], "2026-12-09")
        paused = self.store.update(
            key, changes={"state": "paused", "pause_reason": "Cambió la prioridad", "pause_review_on": "2026-12-15"},
            **self.context,
        )
        self.assertIsNone(paused["blocker"])
        self.assertEqual(paused["pause_review_on"], "2026-12-15")
        self.assertEqual(self.store.list("personal", "board", view="followup"), [])
        done = self.store.update(
            key, changes={"state": "done", "evidence": "Resultados verificados"}, **self.context,
        )
        self.assertEqual(done["closed_on"], "2026-12-10")
        self.assertIsNone(done["pause_review_on"])
        with self.assertRaisesRegex(TaskError, "reopen"):
            self.store.update(key, changes={"state": "in_progress"}, **self.context)
        reopened = self.store.update(
            key, changes={"state": "in_progress", "next_step": "Revisar otro caso"},
            reopen=True, **self.context,
        )
        self.assertIsNone(reopened["closed_on"])
        self.assertEqual(reopened["started_on"], "2026-12-04")
        self.assertEqual(reopened["followup_on"], "2026-12-15")

    def test_snapshots_hide_local_routing_context_and_preserve_destination(self):
        task = self.capture(issue_url="https://github.com/owner/repo/issues/42")
        with self.store.transaction() as db:
            snapshot = json.loads(db.execute("SELECT payload FROM task_outbox").fetchone()[0])
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(snapshot["task_key"], task["task_key"])
        self.assertEqual(snapshot["issue_url"], task["issue_url"])
        for private in ("scope", "context_id", "profile", "project"):
            self.assertNotIn(private, snapshot)
        self.assertEqual(self.store.modes("board"), {"hook_mode": "observe", "sync_mode": "paused"})
        self.store.set_modes(destination="board", sync_mode="manual")
        self.assertEqual(self.store.modes("board")["sync_mode"], "manual")
        self.assertEqual(self.store.modes("another")["sync_mode"], "paused")

    def test_bad_schema_is_reported_without_overwriting_it(self):
        self.store.modes("board")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA user_version=200")
        with self.assertRaisesRegex(TaskError, "schema"):
            self.store.modes("board")

    def test_preexisting_database_with_unsafe_mode_is_rejected(self):
        self.path.touch()
        self.path.chmod(0o644)
        with self.assertRaisesRegex(TaskError, "owner"):
            self.store.modes("board")

    def test_pause_waits_for_old_destination_before_acknowledging_new_board_mode(self):
        self.store.set_modes(destination="board", sync_mode="auto")
        pausing = Event()
        acknowledged = Event()

        def pause():
            pausing.set()
            self.store.set_modes(destination="different-board", sync_mode="paused")
            acknowledged.set()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.store.dispatch_lock("board"):
                future = pool.submit(pause)
                self.assertTrue(pausing.wait(2))
                self.assertFalse(acknowledged.wait(0.03))
                self.assertEqual(self.store.modes("board")["sync_mode"], "auto")
            future.result(timeout=2)
        self.assertEqual(self.store.modes("board")["sync_mode"], "paused")
        self.assertTrue(acknowledged.is_set())
