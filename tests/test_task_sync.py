"""Exercise outbox recovery and the pause barrier against a simulated board."""

import json
import os
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from pathlib import Path
from threading import Event, current_thread
from unittest.mock import patch

from pmflow.github_projects import (
    Board,
    ConcurrentEdit,
    ConfigurationError,
    Item,
    MutationUncertain,
    ReadError,
)
from pmflow.task_cli import _hook_observations
from pmflow.task_policy import TaskPolicy
from pmflow.task_store import TaskError, TaskStore
from pmflow.task_sync import TaskSync

DESTINATION = "fixture-board"
BOARD_URL = "https://github.com/users/example/projects/4"
ISSUE_URL = "https://github.com/example/repository/issues/8"
FOREIGN_ISSUE = "https://github.com/other/repository/issues/8"
ISSUE_ID = "issue-content"
PR_URL = "https://github.com/example/repository/pull/17"


class Interrupted(Exception):
    pass


class FakeBoard:
    def __init__(self):
        self.items = {}
        self.bodies = {}
        self.calls = []
        self.before_dispatch = None
        self.before_write = None
        self.after_write = None
        self.before_verify = None
        self.find_error = False
        self.can_update = True

    def verify(self):
        if self.before_verify:
            self.before_verify()
        return Board("PVT_fixture", BOARD_URL, {}, self.can_update)

    def get_item(self, item_id):
        item = self.items[item_id]
        return replace(item, values=dict(item.values))

    def resolve_issue(self, url):
        if url != ISSUE_URL:
            raise ReadError
        return ISSUE_ID

    def find_draft(self, marker):
        if self.find_error:
            raise ReadError
        return tuple(self.get_item(key) for key, body in self.bodies.items() if marker in body.splitlines())

    def find_issue(self, content_id):
        if self.find_error:
            raise ReadError
        return tuple(item for item in self.items.values() if item.content_id == content_id)

    def _before(self, step, value, before_send):
        if self.before_dispatch:
            self.before_dispatch(step, value)
        if before_send:
            before_send()
        self.calls.append((step, value))
        if self.before_write:
            self.before_write(step, value)

    def _after(self, step, item):
        if self.after_write:
            self.after_write(step, item)
        return self.get_item(item.id)

    def add_draft(self, title, body, *, before_send=None):
        self._before("create_draft", title, before_send)
        suffix = len(self.items) + 1
        item = Item(f"item-{suffix}", f"draft-{suffix}", "DraftIssue", None, False)
        self.items[item.id] = item
        self.bodies[item.id] = body
        return self._after("create_draft", item)

    def add_issue(self, content_id, *, expected_url, before_send=None):
        if expected_url != ISSUE_URL:
            raise ConfigurationError
        self._before("link_issue", content_id, before_send)
        return self._after("link_issue", self.seed_issue())

    def seed_issue(self):
        item = Item("issue-item", ISSUE_ID, "Issue", ISSUE_URL, False)
        self.items[item.id] = item
        return item

    def set_field(self, item_id, field, value, *, expected=None, before_send=None):
        if self.get_item(item_id) != expected:
            raise ConcurrentEdit(self.get_item(item_id))
        self._before(field, value, before_send)
        item = self.items[item_id]
        fields = dict(item.values)
        if value is None:
            fields.pop(field, None)
        else:
            fields[field] = value
        item = replace(item, values=fields)
        self.items[item_id] = item
        return self._after(field, item)

    def change(self, field, value):
        item = next(iter(self.items.values()))
        self.items[item.id] = replace(item, values={**item.values, field: value})


class TaskSyncTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.personal = self.root / "personal"
        self.personal.mkdir()
        self.excluded = self.root / "excluded"
        self.excluded.mkdir()
        repo = self.root / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
        git_config = self.root / "config"
        self.settings = git_config / "pm-flow" / "tasks.toml"
        self.settings.parent.mkdir(parents=True)
        self.settings.write_text(
            f'destination = "{DESTINATION}"\n'
            f'board_url = "{BOARD_URL}"\n'
            f'personal_roots = [{json.dumps(str(self.personal))}]\n'
            f'excluded_roots = [{json.dumps(str(self.excluded))}]\n'
            'categories = ["research"]\n'
            '[[repositories]]\n'
            f'root = {json.dumps(str(repo))}\n'
            'remote = "github.com/example/repository"\n'
            '[github]\n'
            'login = "example"\n'
            'owner = "example"\n'
            'number = 4\n'
            'project_id = "PVT_fixture"\n'
            f'pin_cwd = {json.dumps(str(repo))}\n'
        )
        env = patch.dict(os.environ, {"XDG_CONFIG_HOME": str(git_config)})
        env.start()
        self.addCleanup(env.stop)
        self.store = TaskStore(self.root / "tasks.sqlite3", now=lambda: date(2026, 12, 2))
        self.remote = FakeBoard()
        self.engine = self.new_engine()
        self.context = TaskPolicy.load().context(self.personal, category="research")

    def new_engine(self):
        return TaskSync(self.store, lambda config: self.remote)

    def capture(self, *, title="Check a design", **kwargs):
        return self.store.capture(
            **self.context.store_args(), origin=self.context.origin,
            project="research", title=title, next_step="Read the draft", **kwargs,
        )

    def update(self, task, **changes):
        return self.store.update(
            task["id"], **self.context.store_args(), origin=self.context.origin,
            changes=changes,
        )

    def mode(self, sync_mode, hook_mode=None):
        self.store.set_modes(destination=DESTINATION, sync_mode=sync_mode, hook_mode=hook_mode)

    def sync(self, *, automatic=False, engine=None, destination=DESTINATION):
        return (engine or self.engine).sync("personal", destination, automatic=automatic)["operations"]

    def queue(self):
        return self.engine.queue("personal", DESTINATION)

    def remote_values(self):
        return next(iter(self.remote.items.values())).values

    def test_modes_are_independent_and_sync_is_explicit(self):
        task = self.capture()
        self.assertEqual(self.engine.status(task["id"], task["revision"]), "pending")
        self.assertEqual(self.engine.check()["url"], BOARD_URL)
        self.assertEqual(self.sync()[-1]["status"], "pending")
        self.assertEqual(self.remote.calls, [])
        self.mode("manual", "enforce")
        self.assertEqual(self.sync(automatic=True)[-1]["status"], "pending")
        self.assertEqual(self.remote.calls, [])
        self.mode("manual", "observe")
        self.assertEqual(self.sync()[-1]["status"], "synced")
        self.assertEqual(self.engine.status(task["id"], task["revision"]), "synced")
        self.assertEqual(self.remote.calls[0][0], "create_draft")
        self.assertEqual(self.remote.calls[1], ("publication", "Incompleta"))
        self.assertEqual(self.remote.calls[-1], ("publication", "Confirmada"))

    def test_interrupted_draft_waits_without_match_then_adopts_late_exact_marker(self):
        task = self.capture()
        self.mode("manual")

        def interrupt(step, value):
            if step == "create_draft":
                with self.store.transaction(write=True) as db:
                    row = db.execute("SELECT * FROM task_delivery_attempts").fetchone()
                    self.assertEqual((row["revision"], row["generation"], row["step"]), (1, 1, step))
                    self.assertEqual(row["result"], "in_flight")
                raise Interrupted

        self.remote.before_write = interrupt
        with self.assertRaises(Interrupted):
            self.sync()
        incoming = self.new_engine()
        self.remote.before_write = None
        self.assertEqual(self.sync(engine=incoming)[-1]["detail"], "creation_match_not_found")
        self.assertEqual(self.remote.calls, [("create_draft", "Check a design")])
        marker = f"PM Flow task UUID: {task['id']}"
        near = Item("near", "draft-near", "DraftIssue", None, False)
        self.remote.items[near.id] = near
        self.remote.bodies[near.id] = f"prefix {marker}"
        self.assertEqual(self.sync(engine=incoming)[-1]["status"], "review")
        late = Item("late", "draft-late", "DraftIssue", None, False)
        self.remote.items[late.id] = late
        self.remote.bodies[late.id] = f"Title\n{marker}\nPM Flow key: {task['task_key']}"
        self.assertEqual(self.sync(engine=incoming)[-1]["item_id"], late.id)
        self.assertEqual(self.remote.get_item(near.id).values, {})
        self.assertEqual(self.remote.get_item(late.id).values["publication"], "Confirmada")
        self.assertEqual(sum(step == "create_draft" for step, _ in self.remote.calls), 1)

    def test_uncertain_creation_reports_incomplete_pages_or_multiple_matches(self):
        self.capture()
        self.mode("manual")

        def lost_result(step, item):
            if step == "create_draft":
                raise MutationUncertain

        self.remote.after_write = lost_result
        self.assertEqual(self.sync()[-1]["status"], "review")
        self.remote.find_error = True
        self.assertEqual(self.sync(engine=self.new_engine())[-1]["detail"], "github_read_unavailable")
        original = next(iter(self.remote.items.values()))
        other = replace(original, id="duplicate", content_id="draft-duplicate")
        self.remote.items[other.id] = other
        self.remote.bodies[other.id] = self.remote.bodies[original.id]
        self.remote.find_error = False
        self.assertEqual(self.sync(engine=self.new_engine())[-1]["detail"], "multiple_remote_matches")
        self.assertEqual(self.remote.calls, [("create_draft", "Check a design")])

    def test_lost_link_uses_persisted_content_id(self):
        self.capture(issue_url=ISSUE_URL)
        self.mode("manual")

        def lose_link(step, item):
            if step == "link_issue":
                raise MutationUncertain

        self.remote.after_write = lose_link
        self.assertEqual(self.sync()[-1]["status"], "review")
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT anchor FROM task_delivery_attempts").fetchone()[0], ISSUE_ID)
        self.assertEqual(self.sync(engine=self.new_engine())[-1]["item_id"], "issue-item")
        self.assertEqual([call for call in self.remote.calls if call[0] == "link_issue"], [("link_issue", ISSUE_ID)])

    def test_preexisting_issue_reused_through_review_and_close(self):
        self.remote.seed_issue()
        task = self.capture(issue_url=ISSUE_URL)
        self.mode("auto")
        self.assertEqual(self.sync(automatic=True)[-1]["item_id"], "issue-item")
        self.assertEqual(self.capture(issue_url=ISSUE_URL)["id"], task["id"])
        review = self.update(task, state="in_review", next_step="Read review feedback", evidence=PR_URL)
        self.sync(automatic=True)
        self.assertEqual(self.remote_values()["state"], "En revisión")
        self.assertEqual(self.remote_values()["evidence"], PR_URL)
        self.update(review, state="done", evidence=PR_URL)
        self.sync(automatic=True)
        self.assertEqual(self.remote_values()["state"], "Terminada")
        self.assertEqual(self.remote_values()["closed_on"], "2026-12-02")
        self.assertNotIn("next_step", self.remote_values())
        self.assertFalse(any(step in ("create_draft", "link_issue") for step, _ in self.remote.calls))

    def test_transferred_issue_cannot_be_projected_or_reconciled_by_id(self):
        self.remote.seed_issue()
        task = self.capture(issue_url=ISSUE_URL)
        self.mode("manual")
        self.assertEqual(self.sync()[-1]["status"], "synced")
        linked = self.remote.items["issue-item"]
        self.remote.items[linked.id] = replace(linked, url=FOREIGN_ISSUE)
        self.update(task, next_step="Continue in the authorized repository")
        self.remote.calls.clear()
        result = self.sync()[-1]
        self.assertEqual((result["status"], result["detail"]), ("conflict", "remote_identity_changed"))
        with self.assertRaisesRegex(TaskError, "original project item must be restored"):
            self.engine.reconcile(task["id"], DESTINATION)
        self.assertEqual(self.remote.calls, [])

    def test_read_only_audit_pages_and_records_confirmed_item_drift_while_paused(self):
        first = self.capture()
        second = self.capture(title="Inspect another design")
        third = self.capture(title="Compare alternatives")
        self.mode("manual")
        self.assertTrue(all(row["status"] == "synced" for row in self.sync()))
        self.mode("paused")
        first_item, second_item, _ = self.remote.items.values()
        self.remote.change("next_step", "Manual change")
        self.remote.items[second_item.id] = replace(second_item, archived=True)
        self.remote.calls.clear()
        with patch("pmflow.task_sync._AUDIT_PAGE_SIZE", 2):
            page = self.engine.audit("personal", DESTINATION)
            self.assertEqual(page["audited"], [
                {"task_key": first["task_key"], "revision": 1, "status": "conflict", "detail": "remote_fields_changed"},
                {"task_key": second["task_key"], "revision": 1, "status": "conflict", "detail": "remote_archived"},
            ])
            self.assertIsNotNone(page["next_cursor"])
            final = self.engine.audit("personal", DESTINATION, after=page["next_cursor"])
            self.assertEqual(final["audited"], [{"task_key": third["task_key"], "revision": 1, "status": "verified"}])
            self.assertIsNone(final["next_cursor"])
        self.assertEqual([row["status"] for row in self.queue()], ["conflict", "conflict", "synced"])
        self.assertEqual(self.remote.get_item(first_item.id).values["next_step"], "Manual change")
        self.assertEqual(self.remote.calls, [])
        with self.store.transaction() as db:
            delivery = db.execute("SELECT * FROM task_deliveries WHERE task_id=?", (first["id"],)).fetchone()
            self.assertEqual(json.loads(delivery["confirmed"])["next_step"], "Read the draft")
            self.assertEqual(json.loads(delivery["observed"])["next_step"], "Manual change")

    def test_old_policy_audit_compares_confirmed_cards_without_changing_provenance_or_conflicts(self):
        draft = self.capture()
        issue = self.capture(issue_url=ISSUE_URL, title="Review linked issue")
        self.mode("manual")
        self.sync()
        self.remote.calls.clear()
        self.settings.write_text(self.settings.read_text().replace("example/repository", "example/another"))

        def snapshot():
            with self.store.transaction() as db:
                return [tuple(row) for table in ("task_outbox", "task_deliveries")
                        for row in db.execute(f"SELECT * FROM {table}")]

        before = snapshot()
        results = self.engine.audit("personal", DESTINATION)["audited"]
        self.assertEqual(results, [
            {"task_key": task["task_key"], "revision": 1, "status": "verified",
             "read_only": True, "warning": "queued_context_revoked"}
            for task in (draft, issue)
        ])
        self.remote.change("next_step", "Manual change")
        linked = self.remote.items["issue-item"]
        self.remote.items[linked.id] = replace(linked, content_id="another-issue")
        drift = self.engine.audit("personal", DESTINATION)["audited"]
        self.assertEqual([row["detail"] for row in drift], ["remote_fields_changed", "remote_identity_changed"])
        self.assertTrue(all(row["status"] == "conflict" and row["read_only"] for row in drift))
        self.assertEqual(snapshot(), before)
        self.update(draft, next_step="Revoked checkpoint")
        self.assertEqual(self.sync()[-1]["detail"], "queued_context_revoked")
        self.assertEqual(self.remote.calls, [])

    def test_old_policy_audit_rejects_changed_board_destination_and_replaced_origin(self):
        self.capture()
        self.mode("manual")
        self.sync()
        initial = self.settings.read_text()
        with patch.object(self.remote, "get_item", wraps=self.remote.get_item) as get_item:
            for old, new in (("PVT_fixture", "PVT_other"), (DESTINATION, "another-board")):
                self.settings.write_text(initial.replace(old, new))
                result = self.engine.audit("personal", DESTINATION)["audited"][0]
                self.assertEqual(result["status"], "unavailable")
            self.settings.write_text(initial.replace("example/repository", "example/another"))
            self.personal.rename(self.root / "old")
            self.personal.mkdir()
            result = self.engine.audit("personal", DESTINATION)["audited"][0]
            self.assertEqual(result["status"], "unavailable")
            get_item.assert_not_called()

    def test_policy_revoked_while_reading_audit_cannot_freeze_or_reconcile(self):
        task = self.capture()
        self.mode("manual")
        self.sync()
        initial = self.settings.read_text()
        changed = initial.replace("example/repository", "example/another")
        self.remote.change("next_step", "Remote edit")
        self.remote.before_verify = lambda: self.settings.write_text(changed)
        result = self.engine.audit("personal", DESTINATION)["audited"][0]
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(self.queue()[-1]["status"], "synced")
        self.remote.before_verify = None
        self.settings.write_text(initial)
        self.engine.audit("personal", DESTINATION)
        token = self.engine.reconcile(task["id"], DESTINATION)["review_token"]
        self.settings.write_text(changed)
        with self.assertRaises(TaskError) as error:
            self.engine.reconcile(task["id"], DESTINATION, keep_local=token)
        self.assertEqual(error.exception.code, "queued_context_revoked")
        self.assertEqual(self.queue()[-1]["status"], "conflict")

    def test_read_only_audit_cannot_record_drift_against_a_new_revision(self):
        task = self.capture()
        self.mode("manual")
        self.sync()
        self.remote.calls.clear()
        self.remote.change("next_step", "Manual GitHub change")

        def revise():
            self.update(task, next_step="Local checkpoint while audit reads")

        self.remote.before_verify = revise
        result = self.engine.audit("personal", DESTINATION)["audited"][0]
        self.assertEqual(result["status"], "superseded")
        self.assertEqual([row["status"] for row in self.queue()], ["synced", "pending"])
        self.assertEqual(self.remote.calls, [])

    def test_interrupted_update_recovers_verified_write_and_clears_blocker(self):
        task = self.capture()
        self.mode("manual")
        self.sync()
        blocked = self.update(task, state="blocked", blocker="Waiting for feedback", unblock="Feedback arrives")
        self.remote.calls.clear()

        def interrupt_after_write(step, item):
            if step == "blocker":
                raise Interrupted

        self.remote.after_write = interrupt_after_write
        with self.assertRaises(Interrupted):
            self.sync()
        self.assertEqual(self.remote_values()["publication"], "Incompleta")
        self.assertEqual(self.remote_values()["state"], "En curso")
        self.assertEqual(self.queue()[-1]["step"], "blocker")
        self.remote.after_write = None
        self.assertEqual(self.sync(engine=self.new_engine())[-1]["status"], "synced")
        self.assertEqual(self.remote.calls.count(("blocker", "Waiting for feedback")), 1)
        self.assertEqual(self.remote.calls[-1], ("publication", "Confirmada"))
        self.remote.calls.clear()
        self.update(blocked, state="in_progress")
        self.sync()
        self.assertEqual(self.remote.calls, [
            ("publication", "Incompleta"), ("blocker", None), ("unblock", None),
            ("state", "En curso"), ("publication", "Confirmada"),
        ])

    def test_unknown_update_is_not_assumed_absent_from_old_values(self):
        task = self.capture()
        self.mode("manual")
        self.sync()
        self.update(task, next_step="Read reviewed draft")

        def timeout(step, value):
            if step == "next_step":
                raise MutationUncertain

        self.remote.before_write = timeout
        self.assertEqual(self.sync()[-1]["status"], "review")
        self.remote.before_write = None
        baseline = list(self.remote.calls)
        self.assertEqual(self.sync(engine=self.new_engine())[-1]["detail"], "update_outcome_unknown")
        self.assertEqual(self.remote.calls, baseline)
        self.remote.change("next_step", "Read reviewed draft")
        self.assertEqual(self.sync(engine=self.new_engine())[-1]["status"], "synced")
        self.assertEqual(self.remote.calls[len(baseline):], [("publication", "Confirmada")])

    def test_concurrent_edit_after_first_step_stops_transition_and_new_revisions(self):
        task = self.capture()
        self.mode("manual")
        self.sync()
        self.remote.calls.clear()
        self.update(task, state="blocked", blocker="Waiting on feedback", unblock="Feedback arrives")

        def foreign_write(step, item):
            if step == "publication":
                self.remote.change("next_step", "Manual GitHub change")

        self.remote.after_write = foreign_write
        self.assertEqual(self.sync()[-1]["detail"], "remote_fields_changed")
        self.assertEqual(self.remote.calls, [("publication", "Incompleta")])
        self.assertEqual(self.remote_values()["next_step"], "Manual GitHub change")
        self.update(task, state="in_progress", next_step="Supersede blocked revision")
        self.assertEqual(self.sync(engine=self.new_engine())[-1]["status"], "conflict")
        self.assertEqual(self.remote.calls, [("publication", "Incompleta")])

    def test_conflict_review_can_only_acknowledge_the_latest_observation(self):
        task = self.capture()
        self.mode("manual")
        self.sync()
        self.update(task, next_step="Local revision")
        self.remote.change("next_step", "Remote revision")
        self.assertEqual(self.sync()[-1]["status"], "conflict")
        self.remote.calls.clear()
        review = self.engine.reconcile(task["id"], DESTINATION)
        self.assertEqual(review["confirmed"]["next_step"], "Read the draft")
        self.assertEqual(review["observed"]["next_step"], "Remote revision")
        self.assertEqual(review["local"]["next_step"], "Local revision")
        self.remote.change("next_step", "Another remote revision")
        with self.assertRaisesRegex(TaskError, "reviewed projection changed"):
            self.engine.reconcile(task["id"], DESTINATION, keep_local=review["review_token"])
        self.assertEqual(self.remote.calls, [])
        latest = self.engine.reconcile(task["id"], DESTINATION)
        with self.assertRaisesRegex(TaskError, "reviewed projection changed"):
            self.update(task, next_step="Newer local revision")
            self.engine.reconcile(task["id"], DESTINATION, keep_local=latest["review_token"])
        latest = self.engine.reconcile(task["id"], DESTINATION)
        self.mode("paused")
        self.assertEqual(
            self.engine.reconcile(task["id"], DESTINATION, keep_local=latest["review_token"])["status"],
            "pending",
        )
        self.assertEqual(self.sync()[-1]["status"], "pending")
        self.assertEqual(self.remote.calls, [])
        self.mode("manual")
        self.assertEqual(self.sync()[-1]["status"], "synced")
        self.assertEqual(self.remote.calls, [
            ("publication", "Incompleta"), ("next_step", "Newer local revision"), ("publication", "Confirmada"),
        ])

    def test_hook_diagnostics_expose_only_recognized_observation_and_current_mode(self):
        (self.root / "task-hook-codex.json").write_text(json.dumps({
            "seen_at": 100.3, "event": "PreToolUse", "decision": "observe", "route": "native_edit",
            "enabled": True, "prompt": "Fixture input", "tool_input": {"file": "Fixture path"},
        }))
        (self.root / "task-hook-claude.json").write_text("{{")
        (self.root / "task-hook-omissions-codex.json").write_text(json.dumps({"checkpoints": [
            {"seen_at": 101, "execution": "1" * 64},
            {"seen_at": 104, "execution": "2" * 64},
        ]}))
        (self.root / "task-hook-omissions-claude.json").write_text(json.dumps({"checkpoints": [
            {"seen_at": 101, "execution": "Untrusted execution input"},
        ]}))
        with patch.dict(os.environ, {"PM_FLOW_DATA": str(self.root)}):
            report = _hook_observations("enforce")
        self.assertEqual(report["codex"], {
            "status": "observed", "seen_at": 100.3, "event": "PreToolUse", "decision": "observe",
            "route": "native_edit", "enabled": True, "effective_mode": "enforce",
            "unbound_checkpoints": 2, "last_unbound_checkpoint_at": 104,
        })
        self.assertEqual(report["claude"], {
            "status": "unreadable", "effective_mode": "unknown",
            "unbound_checkpoints": None, "last_unbound_checkpoint_at": None,
        })
        self.assertEqual(report["opencode"], {
            "status": "unseen", "effective_mode": "unknown",
            "unbound_checkpoints": 0, "last_unbound_checkpoint_at": None,
        })

    def test_hook_diagnostics_report_additional_clients(self):
        clients = ("agy", "gemini", "cursor", "omp", "pi", "copilot", "amp", "qwen", "grok")
        for client in clients:
            (self.root / f"task-hook-{client}.json").write_text(json.dumps({
                "seen_at": 100, "event": "Stop", "decision": "observe",
                "route": "unbound_checkpoint", "enabled": True,
            }))
            (self.root / f"task-hook-omissions-{client}.json").write_text(json.dumps({
                "checkpoints": [{"seen_at": 100, "execution": "1" * 64}],
            }))
        with patch.dict(os.environ, {"PM_FLOW_DATA": str(self.root)}):
            report = _hook_observations("enforce")
        for client in clients:
            with self.subTest(client=client):
                self.assertEqual(report[client], {
                    "status": "observed", "seen_at": 100, "event": "Stop", "decision": "observe",
                    "route": "unbound_checkpoint", "enabled": True, "effective_mode": "enforce",
                    "unbound_checkpoints": 1, "last_unbound_checkpoint_at": 100,
                })

    def test_latest_revision_fences_late_create_response_and_reuses_item(self):
        task = self.capture()
        self.mode("manual")
        self.update(task, next_step="Second revision")

        def during_create(step, item):
            if step == "create_draft":
                self.update(task, next_step="Newest revision")

        self.remote.after_write = during_create
        result = self.sync()
        self.assertEqual([row["status"] for row in result], ["superseded", "superseded", "synced"])
        self.assertEqual(self.remote_values()["next_step"], "Newest revision")
        self.assertNotIn(("next_step", "Second revision"), self.remote.calls)
        self.assertEqual(sum(step == "create_draft" for step, _ in self.remote.calls), 1)
        with self.store.transaction() as db:
            attempt = db.execute("SELECT * FROM task_delivery_attempts WHERE step='create_draft'").fetchone()
        self.assertEqual(attempt["revision"], 2)
        self.assertEqual(attempt["result"], "reconciled")
        self.assertEqual(json.loads(attempt["late_response"])["item_id"], "item-1")

    def test_policy_provenance_and_destination_are_revalidated(self):
        self.capture()
        self.mode("manual")
        settings = self.settings.read_text()
        self.settings.write_text(settings.replace('"fixture-board"', '"other-board"'))
        self.assertEqual(self.sync(destination="other-board")[-1]["status"], "destination_changed")
        self.assertEqual(self.sync()[-1]["detail"], "queued_context_revoked")
        self.settings.write_text(settings)
        self.personal.rename(self.excluded / "moved")
        self.personal.mkdir()
        self.assertEqual(self.sync()[-1]["detail"], "queued_context_revoked")
        self.assertEqual(self.remote.calls, [])

    def test_revocation_after_intent_during_provider_preflight_stops_send(self):
        self.capture()
        self.mode("manual")
        settings = self.settings.read_text()

        def revoke(step, value):
            self.remote.before_dispatch = None
            with self.store.transaction() as db:
                self.assertEqual(db.execute("SELECT result FROM task_delivery_attempts").fetchone()[0], "in_flight")
            self.settings.write_text(settings.replace('login = "example"', 'login = "different"'))

        self.remote.before_dispatch = revoke
        self.assertEqual(self.sync()[-1]["detail"], "queued_context_revoked")
        self.assertEqual(self.remote.calls, [])
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT result FROM task_delivery_attempts").fetchone()[0], "not_sent")
            self.assertIsNone(db.execute("SELECT attempt_id FROM task_deliveries").fetchone()[0])
        self.settings.write_text(settings)
        self.assertEqual(self.sync()[-1]["status"], "synced")

    def test_new_revision_during_provider_preflight_retires_unsent_intent(self):
        task = self.capture()
        self.mode("manual")

        def change_revision(step, value):
            self.remote.before_dispatch = None
            self.update(task, next_step="New revision before network dispatch")

        self.remote.before_dispatch = change_revision
        self.assertEqual(self.sync()[-1]["status"], "synced")
        self.assertEqual([call for call in self.remote.calls if call[0] == "create_draft"],
                         [("create_draft", "Check a design")])
        self.assertEqual(self.remote_values()["next_step"], "New revision before network dispatch")
        with self.store.transaction() as db:
            result = db.execute("SELECT result FROM task_delivery_attempts ORDER BY generation").fetchone()[0]
            self.assertEqual(result, "not_sent")

    def test_invalid_outbound_text_and_wrong_credentials_never_mutate(self):
        self.capture()
        self.mode("manual")

        def wrong_viewer():
            raise ConfigurationError

        self.remote.before_verify = wrong_viewer
        self.assertEqual(self.sync()[-1]["detail"], "github_configuration")
        self.remote.before_verify = None
        with self.store.transaction(write=True) as db:
            cached = json.loads(db.execute("SELECT payload FROM task_outbox").fetchone()[0])
            cached["next_step"] = "token = synthetic-integration-fixture"
            db.execute("UPDATE task_outbox SET payload=?", (json.dumps(cached),))
        self.assertEqual(self.sync()[-1]["detail"], "unsafe_content")
        self.assertEqual(self.remote.calls, [])

    def test_provider_read_throttling_preserves_pending_operation(self):
        self.capture()
        self.mode("manual")

        def throttle():
            raise ReadError

        self.remote.before_verify = throttle
        self.assertEqual(self.sync()[-1]["detail"], "github_read_unavailable")
        self.assertEqual(self.remote.calls, [])
        self.remote.before_verify = None
        self.assertEqual(self.sync()[-1]["status"], "synced")

    def test_writer_checks_mode_only_after_entering_pause_barrier(self):
        self.capture()
        self.mode("auto")
        waiting = Event()
        pause_ack = Event()
        original = self.store.dispatch_lock

        @contextmanager
        def delayed(destination):
            if current_thread().name.startswith("writer"):
                waiting.set()
                self.assertTrue(pause_ack.wait(5))
            with original(destination):
                yield

        with patch.object(self.store, "dispatch_lock", delayed), ThreadPoolExecutor(thread_name_prefix="writer") as executor:
            future = executor.submit(self.sync, automatic=True)
            self.assertTrue(waiting.wait(5))
            self.mode("paused")
            pause_ack.set()
            self.assertEqual(future.result(5)[-1]["status"], "pending")
        self.assertEqual(self.remote.calls, [])

    def test_pause_waits_for_one_in_flight_request_and_reactivation_detects_edit(self):
        self.capture()
        self.mode("auto")
        first_write = Event()
        finish_first_write = Event()
        pause_request = Event()
        pause_ack = Event()
        original = self.store.dispatch_lock

        @contextmanager
        def staged(destination):
            writer = current_thread().name.startswith("writer")
            if not writer:
                pause_request.set()
            with original(destination):
                yield
            if writer:
                self.assertTrue(pause_ack.wait(5))

        def block_write(step, value):
            if step == "create_draft":
                first_write.set()
                self.assertTrue(finish_first_write.wait(5))

        def pause():
            self.mode("paused")
            pause_ack.set()

        self.remote.before_write = block_write
        with (patch.object(self.store, "dispatch_lock", staged),
              ThreadPoolExecutor(thread_name_prefix="writer") as writer,
              ThreadPoolExecutor(thread_name_prefix="pauser") as pauser):
            work = writer.submit(self.sync, automatic=True)
            self.assertTrue(first_write.wait(5))
            pause_work = pauser.submit(pause)
            self.assertTrue(pause_request.wait(5))
            self.assertFalse(pause_ack.is_set())
            finish_first_write.set()
            pause_work.result(5)
            self.assertTrue(pause_ack.is_set())
            self.assertEqual(work.result(5)[-1]["status"], "pending")
        self.assertEqual(self.remote.calls, [("create_draft", "Check a design")])
        self.remote.change("next_step", "Manual work while paused")
        self.assertEqual(self.sync(automatic=True, engine=self.new_engine())[-1]["status"], "pending")
        self.mode("auto")
        self.assertEqual(self.sync(automatic=True, engine=self.new_engine())[-1]["detail"], "remote_fields_changed")
        self.assertEqual(self.remote.calls, [("create_draft", "Check a design")])
