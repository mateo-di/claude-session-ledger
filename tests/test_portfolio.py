"""Portfolio reconciliation with synthetic Projects pages and an isolated local state."""

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from test_github_projects import (
    FIELD_NAMES,
    OPTIONS,
    PROJECT_ID,
    board_result,
    envelope,
    field_value,
    item,
    page,
)

from pmflow import legacy, portfolio
from pmflow.github_projects import ConfigurationError, ReadError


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
