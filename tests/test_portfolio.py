"""Portfolio reconciliation with synthetic Projects pages and an isolated local state."""

import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from test_github_projects import (
    FIELD_NAMES,
    ISSUE_URL,
    OPTIONS,
    PROJECT_ID,
    board_result,
    envelope,
    field_value,
    item,
    page,
)

from pmflow import legacy, portfolio
from pmflow.github_projects import (
    ConcurrentEdit,
    ConfigurationError,
    MutationUncertain,
    ReadError,
)
from pmflow.task_store import TaskError


def card(key="IMP-00", *, identifier="A", state="Pendiente", issue=False, **values):
    row = item(item_id=identifier, draft=not issue)
    if issue:
        row["content"].update(state="CLOSED", stateReason="COMPLETED")
    row.update(dict.fromkeys(FIELD_NAMES))
    fields = {"task_key": key, "state": state, "publication": "Confirmada", "next_step": "Next", **values}
    for name, value in fields.items():
        if value is None:
            continue
        if name in OPTIONS:
            row[name] = field_value(name, value, value_type="SingleSelect", response_key="name",
                                    option_id=f"O_{name}_{OPTIONS[name].index(value)}")
        elif name.endswith("_on"):
            row[name] = field_value(name, value, value_type="Date", response_key="date")
        else:
            row[name] = field_value(name, value)
    return row


def item_page(row):
    values = [row[name] for name in FIELD_NAMES if row[name] is not None]
    return envelope(node={**row, "fieldValues": page(values)})


def open_issue(step=0):
    row = card("PLAN-1" if step >= 1 else None, issue=True, state="En curso" if step >= 2 else None,
               next_step="Check fixture" if step >= 3 else None, publication="Confirmada" if step == 4 else None)
    row["content"].update(state="OPEN", stateReason=None)
    return row


LINK = (7, "PLAN-1", "A", ISSUE_URL, "in_progress", "Check fixture")


def cards(*rows, after=None, **changes):
    return board_result(items=page(list(rows), after), **changes)


class PortfolioTest(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data = home / "state"
        self.path = self.data / "portfolio.json"
        self.config = home / ".config" / "pm-flow" / "portfolio.toml"
        self.config.parent.mkdir(parents=True, mode=0o700)
        self.config.write_text(f'version = 1\nlogin = "example"\npin_cwd = "{home}"\n'
                               f'[[destinations]]\nnumber = 7\nproject_id = "{PROJECT_ID}"\n')
        self.config.chmod(0o600)
        self.enterContext(patch.dict(os.environ, {"HOME": str(home), "PM_FLOW_DATA": str(self.data),
                                                 "XDG_CONFIG_HOME": str(home / ".config")}, clear=True))
        self.request = self.enterContext(patch("pmflow.github_projects._gh_request"))

    def check(self, *responses, dry_run=False, accept_fields=None):
        self.request.side_effect = responses
        result = portfolio.reconcile(dry_run=dry_run, accept_fields=accept_fields)
        for config, query, _ in (call.args for call in self.request.call_args_list):
            self.assertEqual(config.owner, "example")
            self.assertEqual(config.login, "example")
            self.assertTrue(query.lstrip().startswith("query "))
        return result

    def test_multiple_destinations_and_pages_preserve_board_and_key(self):
        self.config.write_text(self.config.read_text() + '[[destinations]]\nnumber = 9\nproject_id = "PVT_other"\n')
        another = {"number": 9, "id": "PVT_other", "url": "https://github.com/users/example/projects/9"}
        row = card("PORT-other")
        row["project"]["id"] = another["id"]
        responses = [board_result(), cards(card(), after="p2"), cards(card("PM-1", identifier="B")),
                     board_result(**another), cards(row, **another)]
        for _ in range(2):
            result = self.check(*responses)
            self.assertEqual((2, 3, []), (result["boards"], result["items"], result["findings"]))
        self.assertEqual("p2", self.request.call_args_list[2].args[2]["after"])
        saved = json.loads(self.path.read_text())["boards"]
        self.assertEqual("IMP-00", saved[PROJECT_ID]["items"]["A"]["values"]["task_key"])
        self.assertEqual("PORT-other", saved["PVT_other"]["items"]["A"]["values"]["task_key"])
        self.assertEqual(0o600, self.path.stat().st_mode & 0o777)
        self.assertFalse((self.data / "tasks.sqlite3").exists())

    def test_missing_duplicate_overdue_and_incomplete(self):
        result = self.check(board_result(), cards(
            card(followup_on="2000-01-01"), card(identifier="B", state="Terminada", followup_on="2000-01-01"),
            card(None, identifier="C", state=None, publication=None, next_step=None),
        ), dry_run=True)
        reasons = [f["reason"] for f in result["findings"]]
        self.assertCountEqual(["overdue", "duplicate_key", "duplicate_key", "missing_key", "missing_state",
                               "unconfirmed", "missing_next_step"], reasons)
        self.assertEqual(1, result["overdue"])
        self.assertFalse(self.path.exists())

    def test_issue_and_pr_proposals_do_not_change_state(self):
        url = "https://github.com/example/repo/pull/12"
        for status, reason in (("MERGED", "pr_merged"), ("CLOSED", "pr_closed")):
            result = self.check(board_result(), cards(
                card(issue=True), card("X", identifier="B", state="En revisión", evidence=url)),
                envelope(repository={"pullRequest": {"url": url, "state": status}}))
            self.assertCountEqual(["issue_completed", reason], [f["reason"] for f in result["findings"]])
            saved = json.loads(self.path.read_text())["boards"][PROJECT_ID]["items"]
            self.assertEqual("Pendiente", saved["A"]["values"]["state"])
            self.assertEqual("En revisión", saved["B"]["values"]["state"])

    def test_never_follows_cross_owner_evidence(self):
        external = card(issue=True)
        external["content"]["url"] = "https://github.com/employer/repo/issues/8"
        result = self.check(board_result(), cards(external, card(
            "X", identifier="B", state="En revisión", evidence="https://github.com/employer/repo/pull/8",
        )))
        self.assertCountEqual(["excluded_issue", "unverified_evidence"], [f["reason"] for f in result["findings"]])
        self.assertEqual(2, self.request.call_count)

    def test_drift_and_archival(self):
        self.check(board_result(), cards(card(), card("X", identifier="B")))
        old = self.path.read_bytes()
        responses = (board_result(), cards(card(next_step="Updated")))
        result = self.check(*responses, dry_run=True)
        self.assertEqual(old, self.path.read_bytes())
        self.assertEqual(["fields_changed", "missing_item"], [f["reason"] for f in result["findings"]])
        self.assertEqual(["next_step"], result["findings"][0]["fields"])
        self.assertEqual(1, self.check(*responses)["items"])
        self.assertEqual(1, self.check(*responses)["items"])

    def test_persistent_changes_require_a_saved_token_and_fresh_matching_read(self):
        self.check(board_result(), cards(card()))
        responses = (board_result(), cards(card(next_step="Changed")))
        preview = self.check(*responses, dry_run=True)
        self.assertIsNone(preview["review_token"])
        changed = self.check(*responses)
        token = changed["review_token"]
        self.assertTrue(token)
        self.assertEqual(changed, self.check(*responses))
        old = self.path.read_bytes()
        snapshot = json.loads(old)
        self.assertEqual(changed["findings"], snapshot["findings"])
        self.assertEqual(token, snapshot["review_token"])
        with self.assertRaises(ConfigurationError):
            self.check(board_result(), cards(card(next_step="Changed again")), accept_fields=token)
        self.assertEqual(old, self.path.read_bytes())
        accepted = self.check(*responses, accept_fields=token)
        self.assertIsNone(accepted["review_token"])
        self.assertEqual([], accepted["findings"])
        self.assertEqual(accepted, self.check(*responses))
        with self.assertRaises(ConfigurationError):
            self.check(*responses, accept_fields=token)

    def test_key_changes_and_reuse_stay_in_review_across_runs(self):
        self.check(board_result(), cards(card()))
        for _ in range(2):
            result = self.check(board_result(), cards(card("IMP-01"), card(identifier="B")))
            reasons = [finding["reason"] for finding in result["findings"]]
            self.assertIn("identity_changed", reasons)
            self.assertIn("duplicate_key", reasons)
            items = json.loads(self.path.read_text())["boards"][PROJECT_ID]["items"]
            self.assertEqual("IMP-00", items["A"]["binding"]["key"])
            self.assertNotIn("binding", items["B"])

    def test_acknowledgment_does_not_resolve_identity_conflicts(self):
        self.check(board_result(), cards(card()))
        responses = (board_result(), cards(card("NEW-KEY")))
        token = self.check(*responses)["review_token"]
        result = self.check(*responses, accept_fields=token)
        self.assertEqual(["identity_changed"], [f["reason"] for f in result["findings"]])

    def test_incomplete_reads_never_replace_the_mirror(self):
        self.check(board_result(), cards(card()))
        saved = self.path.read_bytes()
        for responses in ([cards(public=True)], [cards(closed=True)], [cards(login="other")],
                          [cards(card(), after="p"), cards(after="p")], [cards(card(), card())],
                          [cards(card(), after="p"), {"errors": [{"message": "example"}]}]):
            with self.assertRaises((ReadError, ConfigurationError)):
                self.check(board_result(), *responses)
            self.assertEqual(saved, self.path.read_bytes())

    def test_cli_rejects_untrusted_config_without_contacting_github(self):
        self.config.chmod(0o644)
        output = io.StringIO()
        with (
            patch.object(sys, "argv", ["pm", "portfolio", "--json"]),
            redirect_stdout(output),
            self.assertRaises(SystemExit) as exit_code,
        ):
            legacy.main()
        self.assertEqual(1, exit_code.exception.code)
        self.assertFalse(json.loads(output.getvalue())["ok"])
        self.request.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_symlink_lock_and_invalid_node_id_stop_before_github(self):
        self.data.mkdir()
        (self.data / "portfolio.lock").symlink_to(self.config)
        with self.assertRaises(OSError):
            portfolio.reconcile()
        self.config.write_text(self.config.read_text().replace(PROJECT_ID, "not-a-project"))
        with self.assertRaises(ConfigurationError):
            portfolio.reconcile()
        self.request.assert_not_called()

    def test_config_requires_explicit_unique_personal_destinations(self):
        base = self.config.read_text()
        for extra in ('owner = "someone-else"\n', '[[destinations]]\nnumber = 7\nproject_id = "other"\n',
                      '[[destinations]]\nnumber = 8\nproject_id = "PVT_example"\n'):
            self.config.write_text(base + extra)
            with self.assertRaises(ConfigurationError):
                portfolio.reconcile()
        self.request.assert_not_called()

    def preview(self, row=None, *, field="next_step", value="Review report"):
        row = row or card()
        self.check(board_result(), cards(row))
        self.request.side_effect = [board_result(), cards(row)]
        result = portfolio.update(7, "IMP-00", field, value)
        self.assertEqual("preview", result["status"])
        self.assertFalse(self.mutations())
        return result["review_token"]

    def mutations(self):
        return [call.args[2]["input"] for call in self.request.call_args_list
                if call.args[1].lstrip().startswith("mutation")]

    def assert_link_guarded(self, status):
        journal = json.loads((self.data / "portfolio-write.json").read_text())
        self.assertEqual("uncertain", journal["status"])
        self.assertEqual(status, journal["link_status"])
        self.assertIsNone(journal["key"])
        self.assertEqual("PLAN-1", journal["link"]["fields"]["task_key"])

    def link_send(self, step, *, uncertain=False):
        row = open_issue(step)
        self.request.side_effect = [board_result(), cards(row)]
        review = portfolio.link_issue(*LINK)
        self.assertEqual("preview", review["status"])
        if step:
            self.assert_link_guarded("preview")
        self.assertEqual(step, review["verified_steps"])
        self.assertEqual(step, len(self.mutations()))
        self.request.side_effect = [
            board_result(), cards(row), board_result(), item_page(row), board_result(), cards(row),
            {"errors": [{"message": "timeout"}]} if uncertain else envelope(
                updateProjectV2ItemFieldValue={"projectV2Item": row}),
            item_page(open_issue(step + 1)),
        ]
        return portfolio.link_issue(*LINK, apply=review["review_token"])

    def test_link_issue_reviews_each_field_and_publishes_last(self):
        self.check(board_result(), cards(open_issue()))
        for step, name in enumerate(("task_key", "state", "next_step", "publication")):
            result = self.link_send(step)
            self.assertEqual(("confirmed", name), (result["status"], result["field"]))
            self.assertEqual("F_" + name, self.mutations()[-1]["fieldId"])
            if step < 3:
                self.assert_link_guarded("confirmed")
            if step == 0:
                with self.assertRaises(TaskError):
                    portfolio.update(7, "PLAN-1", "next_step", "Another")
                with self.assertRaises(TaskError):
                    portfolio.link_issue(*LINK[:-1], "Another")
                self.request.side_effect = [board_result(), cards(open_issue(1))]
                portfolio.reconcile()
        self.assertEqual({"singleSelectOptionId": "O_publication_1"}, self.mutations()[-1]["value"])
        self.assertEqual("confirmed", json.loads((self.data / "portfolio-write.json").read_text())["status"])
        self.assertFalse(any("body" in call.args[1] or "addProject" in call.args[1]
                             for call in self.request.call_args_list))
        self.request.side_effect = [board_result(), cards(open_issue(4))]
        portfolio.reconcile()
        row = json.loads(self.path.read_text())["boards"][PROJECT_ID]["items"]["A"]
        self.assertEqual("PLAN-1", row["binding"]["key"])
        self.assertEqual(4, len(self.mutations()))

    def test_link_issue_requires_blank_open_unbound_card_and_safe_arguments(self):
        with self.assertRaises(TaskError):
            portfolio.link_issue(*LINK)
        blank = open_issue()
        self.check(board_result(), cards(blank))
        for index, value in ((0, 8), (1, "pm-123"), (2, "B"), (3, ISSUE_URL + "?ref=1"),
                             (3, ISSUE_URL.replace("example", "other")), (3, ISSUE_URL + "1"),
                             (4, "done"), (5, "/Users/example/path")):
            args = list(LINK)
            args[index] = value
            with self.subTest(index=index, value=value), self.assertRaises((ConfigurationError, TaskError)):
                portfolio.link_issue(*args)
        for changed in (open_issue(1), card(issue=True), card(), dict(blank, blocker=field_value("blocker", "old"))):
            self.check(board_result(), cards(changed))
            with self.assertRaises(TaskError):
                portfolio.link_issue(*LINK)
        self.check(board_result(), cards(blank))
        with self.assertRaises(TaskError):
            portfolio.link_issue(*LINK)
        self.assertFalse(self.mutations())

    def test_link_issue_rejects_sensitive_key_before_review(self):
        key = "ghp_" + "x" * 36
        self.assertTrue(portfolio.IDENTIFIER.fullmatch(key))
        with self.assertRaises(TaskError) as caught:
            portfolio.link_issue(7, key, *LINK[2:])
        self.assertEqual("unsafe_content", caught.exception.code)
        self.request.assert_not_called()
        self.assertFalse((self.data / "portfolio-write.json").exists())

    def test_link_issue_rejects_key_in_pending_reference(self):
        self.check(board_result(), cards(open_issue(), card("PLAN-1", identifier="B", publication=None)))
        self.check(board_result(), cards(open_issue(), card("OTHER", identifier="B", publication=None)))
        with self.assertRaises(TaskError) as caught:
            portfolio.link_issue(*LINK)
        self.assertEqual("ambiguous_card", caught.exception.code)
        self.assertFalse((self.data / "portfolio-write.json").exists())

    def test_link_issue_rejects_saved_missing_bindings_and_archived_conflicts(self):
        blank = open_issue()
        self.check(board_result(), cards(blank))
        other = open_issue()
        other["id"] = "B"
        other["isArchived"] = True
        for duplicate in (other, dict(card("PLAN-1", identifier="B"), isArchived=True)):
            self.request.side_effect = [board_result(), cards(blank, after="more"), cards(duplicate)]
            with self.assertRaises(TaskError):
                portfolio.link_issue(*LINK)
        self.check(board_result(), cards(blank, card("PLAN-1", identifier="B")))
        self.check(board_result(), cards(blank))
        with self.assertRaises(TaskError):
            portfolio.link_issue(*LINK)
        self.assertFalse(self.mutations())

    def test_link_issue_rejects_legacy_issue_even_without_delivery(self):
        self.check(board_result(), cards(open_issue()))
        path = self.data / "tasks.sqlite3"
        path.touch(mode=0o600)
        db = sqlite3.connect(path)
        try:
            db.executescript("CREATE TABLE task_settings(name, value); INSERT INTO task_settings VALUES ('sync_mode', 'manual');"
                             "CREATE TABLE tasks(issue_url);")
            db.execute("INSERT INTO tasks VALUES (?)", (ISSUE_URL.upper(),))
            db.commit()
        finally:
            db.close()
        with self.assertRaises(TaskError) as caught:
            portfolio.link_issue(*LINK)
        self.assertEqual("legacy_task", caught.exception.code)
        self.assertFalse(self.mutations())

    def test_link_issue_cli_token_binds_plan_and_rechecks_permission_and_drift(self):
        blank = open_issue()
        self.check(board_result(), cards(blank))
        self.request.side_effect = [board_result(), cards(blank)]
        output = io.StringIO()
        argv = ["pm", "portfolio-link-issue", "7", "PLAN-1", "--item-id", "A", "--issue-url", ISSUE_URL,
                "--state", "in_progress", "--next-step", "Check fixture", "--json"]
        with patch.object(sys, "argv", argv), redirect_stdout(output):
            legacy.main()
        token = json.loads(output.getvalue())["review_token"]
        self.request.side_effect = [board_result(), cards(blank)]
        with self.assertRaises(TaskError):
            portfolio.link_issue(*LINK[:-1], "Changed", apply=token)
        closed = open_issue()
        closed["content"].update(state="CLOSED", stateReason="COMPLETED")
        for final in (cards(closed), cards(open_issue(1)), cards(blank, public=True),
                      cards(blank, viewerCanUpdate=False), cards(blank, card("PLAN-1", identifier="B"))):
            self.request.side_effect = [board_result(), cards(blank), board_result(), item_page(blank),
                                        board_result(), final]
            with self.assertRaises((TaskError, ConfigurationError)):
                portfolio.link_issue(*LINK, apply=token)
        store = portfolio.TaskStore()
        store.set_modes(destination="pilot", sync_mode="paused")
        with self.assertRaises(TaskError) as caught:
            portfolio.link_issue(*LINK, apply=token)
        self.assertEqual("paused", caught.exception.code)
        self.assertFalse(self.mutations())

    def test_link_issue_uncertainty_requires_exact_recovery_without_resending(self):
        self.check(board_result(), cards(open_issue()))
        self.link_send(0)
        with self.assertRaises(MutationUncertain):
            self.link_send(1, uncertain=True)
        self.assert_link_guarded("uncertain")
        with self.assertRaises(MutationUncertain):
            portfolio.update(7, "PLAN-1", None, None, recover=True)
        with self.assertRaises(MutationUncertain):
            portfolio.link_issue(*LINK)
        self.request.side_effect = [board_result(), cards(open_issue(1)), board_result(), cards(open_issue(2))]
        with self.assertRaises(MutationUncertain):
            portfolio.link_issue(*LINK, recover=True)
        self.assertEqual("recovered", portfolio.link_issue(*LINK, recover=True)["status"])
        self.assert_link_guarded("recovered")
        self.assertEqual("next_step", self.link_send(2)["field"])
        with self.assertRaises(MutationUncertain):
            self.link_send(3, uncertain=True)
        self.assert_link_guarded("uncertain")
        self.request.side_effect = [board_result(), cards(open_issue(4))] * 2
        portfolio.reconcile()
        self.assertEqual("recovered", portfolio.link_issue(*LINK, recover=True)["status"])
        self.assertEqual(4, len(self.mutations()))

    def test_one_reviewed_field_only_and_no_token_replay(self):
        token = self.preview()
        self.request.side_effect = [
            board_result(), cards(card()), board_result(), item_page(card()), board_result(), cards(card()),
            envelope(updateProjectV2ItemFieldValue={"projectV2Item": card()}),
            item_page(card(next_step="Review report")),
        ]
        change = (7, "IMP-00", "next_step", "Review report")
        result = portfolio.update(*change, apply=token)
        self.assertEqual("confirmed", result["status"])
        self.assertEqual([{"projectId": PROJECT_ID, "itemId": "A", "fieldId": "F_next_step",
                           "value": {"text": "Review report"}}], self.mutations())
        with self.assertRaises(TaskError):
            portfolio.update(*change, apply=token)
        self.assertEqual(1, len(self.mutations()))
        self.assertFalse((self.data / "tasks.sqlite3").exists())

    def test_issue_state_only_on_another_board(self):
        other = {"number": 9, "id": "PVT_other", "url": "https://github.com/users/example/projects/9"}
        self.config.write_text(self.config.read_text() + '[[destinations]]\nnumber = 9\nproject_id = "PVT_other"\n')
        row = card(issue=True)
        updated = card(issue=True, state="Terminada")
        for current in (row, updated):
            current["project"]["id"] = other["id"]
        board = board_result(**other)
        self.check(board_result(), cards(), board, cards(row, **other))
        self.request.side_effect = [
            board, cards(row, **other), board, cards(row, **other), board,
            item_page(row), board, cards(row, **other),
            envelope(updateProjectV2ItemFieldValue={"projectV2Item": row}),
            item_page(updated),
        ]
        change = (9, "IMP-00", "state", "done")
        token = portfolio.update(*change)["review_token"]
        self.assertEqual("confirmed", portfolio.update(*change, apply=token)["status"])
        self.assertEqual([{"projectId": "PVT_other", "itemId": "A", "fieldId": "F_state",
                           "value": {"singleSelectOptionId": "O_state_5"}}], self.mutations())

    def test_review_rejects_changed_value_or_config(self):
        token = self.preview()
        self.request.side_effect = [board_result(), cards(card())] * 2
        with self.assertRaises(TaskError):
            portfolio.update(7, "IMP-00", "next_step", "Other", apply=token)
        self.config.write_text(self.config.read_text() + '[[destinations]]\nnumber = 9\nproject_id = "PVT_other"\n')
        with self.assertRaises(TaskError):
            portfolio.update(7, "IMP-00", "next_step", "Review report", apply=token)
        self.assertFalse(self.mutations())

    def test_missing_moved_archived_changed_and_duplicate_cards_cannot_apply(self):
        token = self.preview()
        moved = card()
        moved["project"]["id"] = "PVT_other"
        archived = card()
        archived["isArchived"] = True
        for fresh in (cards(), cards(moved), cards(archived), cards(card(identifier="B")),
                      cards(card(next_step="Other")), cards(card(), card(identifier="B")),
                      cards(card(publication="Incompleta"))):
            self.request.side_effect = [board_result(), fresh]
            with self.assertRaises((ReadError, TaskError)):
                portfolio.update(7, "IMP-00", "next_step", "Review report", apply=token)
        self.assertFalse(self.mutations())

    def test_pending_drift_or_foreign_issue_does_not_offer_review(self):
        self.check(board_result(), cards(card()))
        self.check(board_result(), cards(card(next_step="Changed")))
        with self.assertRaises(TaskError):
            portfolio.update(7, "IMP-00", "state", "in_progress")
        foreign = card(issue=True)
        foreign["content"]["url"] = "https://github.com/employer/repo/issues/1"
        self.check(board_result(), cards(foreign))
        with self.assertRaises(TaskError):
            portfolio.update(7, "IMP-00", "state", "in_progress")
        self.assertFalse(self.mutations())

    def test_pilot_keys_and_existing_legacy_deliveries_never_use_portfolio(self):
        for key in ("PM-7", "pm-8", "PM-003"):
            with self.assertRaises(TaskError):
                portfolio.update(7, key, "state", "in_progress")
        self.check(board_result(), cards(card()))
        db_path = self.data / "tasks.sqlite3"
        db_path.touch(mode=0o600)
        db = sqlite3.connect(db_path)
        try:
            db.executescript("CREATE TABLE task_settings(name, value); INSERT INTO task_settings VALUES ('sync_mode', 'auto');"
                             "CREATE TABLE tasks(issue_url); CREATE TABLE task_deliveries(item_id, content_id);"
                             "INSERT INTO task_deliveries VALUES ('A', 'legacy');")
        finally:
            db.close()
        with self.assertRaises(TaskError):
            portfolio.update(7, "IMP-00", "state", "in_progress")
        self.assertFalse(self.mutations())

    def test_linked_issue_must_be_completed_even_with_text_evidence(self):
        for issue_state, reason in (("OPEN", None), ("CLOSED", "NOT_PLANNED")):
            row = card(issue=True, evidence="Reviewed")
            row["content"].update(state=issue_state, stateReason=reason)
            self.check(board_result(), cards(row))
            with self.assertRaises(TaskError):
                portfolio.update(7, "IMP-00", "state", "done")
        self.assertFalse(self.mutations())

    def test_reopened_linked_issue_invalidates_an_otherwise_valid_review(self):
        row = card(issue=True)
        token = self.preview(row, field="state", value="done")
        reopened = card(issue=True)
        reopened["content"].update(state="OPEN", stateReason="REOPENED")
        self.request.side_effect = [board_result(), cards(row), board_result(), item_page(row),
                                    board_result(), cards(reopened)]
        with self.assertRaises(TaskError) as caught:
            portfolio.update(7, "IMP-00", "state", "done", apply=token)
        self.assertEqual("changed_card", caught.exception.code)
        self.assertFalse(self.mutations())

    def test_pausing_after_review_prevents_dispatch(self):
        token = self.preview()
        portfolio.TaskStore().set_modes(destination="pilot", sync_mode="paused")
        with self.assertRaises(TaskError) as caught:
            portfolio.update(7, "IMP-00", "next_step", "Review report", apply=token)
        self.assertEqual("paused", caught.exception.code)
        self.assertFalse(self.mutations())

    def test_invalid_field_or_sensitive_text_never_dispatched(self):
        self.check(board_result(), cards(card()))
        for field, value in (("state", "done"), ("state", "blocked"), ("state", "paused"),
                             ("state", "in_review"), ("state", "pending"), ("evidence", "text"),
                             ("next_step", "/Users/example/file"), ("next_step", "password=test-value"),
                             ("next_step", "https://github.com/employer/repo/issues/1")):
            with self.assertRaises(TaskError):
                portfolio.update(7, "IMP-00", field, value)
        self.assertFalse(self.mutations())

    def test_last_moment_edit_and_uncertain_response(self):
        token = self.preview()
        change = (7, "IMP-00", "next_step", "Review report")
        self.request.side_effect = [board_result(), cards(card()), board_result(), item_page(card(next_step="Later"))]
        with self.assertRaises(ConcurrentEdit):
            portfolio.update(*change, apply=token)
        self.assertFalse(self.mutations())
        self.request.side_effect = [
            board_result(), cards(card()), board_result(), item_page(card()), board_result(), cards(card()),
            {"errors": [{"message": "timeout"}]},
        ]
        with self.assertRaises(MutationUncertain):
            portfolio.update(*change, apply=token)
        with self.assertRaises(MutationUncertain):
            portfolio.update(*change, apply=token)
        with self.assertRaises(MutationUncertain):
            portfolio.update(*change)
        self.request.side_effect = [board_result(), cards(card()), board_result(), cards(card(next_step="Review report"))]
        with self.assertRaises(MutationUncertain):
            portfolio.update(7, "IMP-00", None, None, recover=True)
        output = io.StringIO()
        with (
            patch.object(sys, "argv", ["pm", "portfolio-update", "7", "IMP-00", "--recover", "--json"]),
            redirect_stdout(output),
        ):
            legacy.main()
        self.assertEqual("recovered", json.loads(output.getvalue())["status"])
        self.assertEqual("recovered", json.loads((self.data / "portfolio-write.json").read_text())["status"])
        self.assertEqual(1, len(self.mutations()))
