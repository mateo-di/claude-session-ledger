"""Exercise the Projects transport without a live board or credentials."""

import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from pmflow.github_projects import (
    BoardConfig,
    ConcurrentEdit,
    ConfigurationError,
    GitHubProjects,
    Item,
    MutationUncertain,
    ReadError,
)

PROJECT_ID = "PVT_example"
ITEM_ID = "PVTI_example"
DRAFT_ID = "DI_example"
ISSUE_ID = "I_example"
PROJECT_URL = "https://github.com/users/example/projects/7"
ISSUE_URL = "https://github.com/example/repository/issues/8"
MARKER = "<!-- pm:0384831d-d44f-49c9-970e-dbd5a02b2273 -->"
CONFIG = BoardConfig("example", "example", 7, PROJECT_ID, Path("/trusted/board"))
FIELD_NAMES = {
    "task_key": "Clave PM",
    "state": "Estado PM",
    "next_step": "Próximo paso",
    "blocker": "Bloqueo",
    "unblock": "Desbloqueo",
    "pause_reason": "Motivo de pausa",
    "evidence": "Evidencia",
    "started_on": "Inicio",
    "progressed_on": "Último avance",
    "followup_on": "Seguimiento",
    "pause_review_on": "Revisar pausa",
    "closed_on": "Cierre",
    "publication": "Publicación PM",
}
OPTIONS = {
    "state": [
        "Pendiente",
        "En curso",
        "En revisión",
        "Bloqueada",
        "Pausada",
        "Terminada",
    ],
    "publication": ["Incompleta", "Confirmada"],
}


def envelope(**objects):
    return {"data": objects}


def page(nodes, after=None):
    return {
        "nodes": nodes,
        "pageInfo": {"hasNextPage": after is not None, "endCursor": after},
    }


def board_fields():
    fields = []
    for key, name in FIELD_NAMES.items():
        row = {
            "id": "F_" + key,
            "name": name,
            "isIssueField": False,
            "dataType": "DATE" if key.endswith("_on") else "TEXT",
        }
        if key in OPTIONS:
            row["dataType"] = "SINGLE_SELECT"
            row["options"] = [
                {"name": value, "id": f"O_{key}_{idx}"}
                for idx, value in enumerate(OPTIONS[key])
            ]
        fields.append(row)
    return fields


def board_result(*, login="example", fields=None, after=None, **project_changes):
    project = {
        "id": PROJECT_ID,
        "number": 7,
        "url": PROJECT_URL,
        "owner": {"login": "example"},
        "public": False,
        "closed": False,
        "viewerCanUpdate": True,
        "fields": page(board_fields() if fields is None else fields, after),
    }
    project.update(project_changes)
    return envelope(viewer={"login": login}, user={"projectV2": project})


def item(
    *, draft=True, item_id=ITEM_ID, archived=False, body=MARKER, values=None, after=None
):
    return {
        "id": item_id,
        "type": "DRAFT_ISSUE" if draft else "ISSUE",
        "isArchived": archived,
        "project": {"id": PROJECT_ID},
        "content": (
            {"__typename": "DraftIssue", "id": DRAFT_ID, "body": body}
            if draft
            else {"__typename": "Issue", "id": ISSUE_ID, "url": ISSUE_URL}
        ),
        "fieldValues": page(values or [], after),
    }


def field_value(key, value, *, value_type="Text", response_key="text", option_id=None):
    return {
        "field": {"id": "F_" + key},
        "__typename": f"ProjectV2ItemField{value_type}Value",
        response_key: value,
        "optionId": option_id,
    }


class TestGitHubProjects(unittest.TestCase):
    def provider(self, *responses, config=CONFIG):
        gateway = mock.Mock(side_effect=responses)
        return GitHubProjects(config, gateway), gateway

    def test_subprocess_enforces_board_pin_and_drops_credential_environment(self):
        supplied = {
            "HOME": "/home/example",
            "PATH": "/bin",
            "XDG_CONFIG_HOME": "/home/example/config",
            "GH_TOKEN": "dummy",
            "GITHUB_TOKEN": "dummy",
            "GH_ENTERPRISE_TOKEN": "dummy",
            "GH_HOST": "other.example",
            "GH_CONFIG_DIR": "/untrusted",
            "GH_REPO": "wrong/repo",
            "GH_AUTOACCOUNT_USER": "wrong",
            "GH_DEBUG": "api",
            "LD_PRELOAD": "/untrusted",
        }
        finished = subprocess.CompletedProcess([], 0, json.dumps(board_result()), "")
        with (
            mock.patch.dict(os.environ, supplied, clear=True),
            mock.patch(
                "pmflow.github_projects.subprocess.run",
                return_value=finished,
            ) as run,
        ):
            self.assertEqual(PROJECT_URL, GitHubProjects(CONFIG).verify().url)
        argv = run.call_args.args[0]
        self.assertEqual(
            [
                "gh",
                "autoaccount",
                "exec",
                "--require-pin",
                "--expect-user",
                "example",
                "--verify-identity",
                "--",
                "gh",
                "api",
                "graphql",
                "--hostname",
                "github.com",
                "--input",
                "-",
            ],
            argv,
        )
        kwargs = run.call_args.kwargs
        self.assertEqual(CONFIG.pin_cwd, kwargs["cwd"])
        self.assertEqual("1", kwargs["env"]["GH_PROMPT_DISABLED"])
        self.assertEqual("/home/example", kwargs["env"]["HOME"])
        self.assertFalse(
            (set(supplied) - {"HOME", "PATH", "XDG_CONFIG_HOME"}) & kwargs["env"].keys()
        )
        self.assertEqual(
            {"owner": "example", "number": 7, "after": None},
            json.loads(kwargs["input"])["variables"],
        )

    def test_rejects_other_or_invalid_boards_before_any_mutation(self):
        changes = [
            {"login": "different-user"},
            {"owner": {"login": "different-owner"}},
            {"id": "PVT_other"},
            {"number": 8},
            {"public": True},
            {"closed": True},
            {"viewerCanUpdate": False},
            {"url": "https://example.org/users/example/projects/7"},
        ]
        for change in changes:
            with self.subTest(change=change):
                projects, gateway = self.provider(board_result(**change))
                with self.assertRaises(ConfigurationError):
                    projects.add_draft("Draft", MARKER)
                self.assertEqual(1, gateway.call_count)

    def test_pages_and_pins_metadata_before_mutating(self):
        fields = board_fields()
        projects, gateway = self.provider(
            board_result(fields=fields[:5], after="more"),
            board_result(fields=fields[5:]),
            board_result(
                fields=[
                    dict(row, id="REPLACED") if row["name"] == "Bloqueo" else row
                    for row in fields
                ]
            ),
        )
        self.assertEqual(
            "O_state_2", projects.verify().fields["state"].options["En revisión"]
        )
        self.assertEqual("more", gateway.call_args.args[1]["after"])
        with self.assertRaisesRegex(ConfigurationError, "pinned ID"):
            projects.add_draft("Draft", MARKER)
        self.assertEqual(3, gateway.call_count)

    def test_rejects_missing_duplicate_or_wrong_type_field_and_missing_option(self):
        rows = board_fields()
        for fields in (
            rows[1:],
            [*rows, rows[0]],
            [dict(rows[0], dataType="DATE"), *rows[1:]],
            [dict(rows[0], isIssueField=True), *rows[1:]],
            [
                dict(row, options=[]) if row["name"] == "Estado PM" else row
                for row in rows
            ],
        ):
            with self.subTest(fields=fields[:1]):
                projects, gateway = self.provider(board_result(fields=fields))
                with self.assertRaises(ConfigurationError):
                    projects.add_draft("Draft", MARKER)
                self.assertEqual(1, gateway.call_count)

    def test_find_draft_uses_exact_marker_and_includes_archived_pages(self):
        projects, gateway = self.provider(
            board_result(),
            envelope(node={"items": page([item(body="foo " + MARKER)], "after")}),
            envelope(
                node={
                    "items": page(
                        [item(item_id="archived", archived=True, body=f"\n{MARKER}\n")]
                    )
                }
            ),
        )
        (result,) = projects.find_draft(MARKER)
        self.assertEqual(
            ("archived", DRAFT_ID, "DraftIssue", None, True),
            (
                result.id,
                result.content_id,
                result.content_type,
                result.url,
                result.archived,
            ),
        )
        self.assertIn(
            "archivedStates: [NOT_ARCHIVED, ARCHIVED]", gateway.call_args.args[0]
        )
        self.assertEqual("after", gateway.call_args.args[1]["after"])

    def test_read_page_returns_complete_managed_values_and_continuation(self):
        projects, gateway = self.provider(
            board_result(),
            envelope(node={"items": page([item()], "more")}),
            envelope(node=item(values=[field_value("next_step", "Check the result")])),
            board_result(),
            envelope(node={"items": page([])}),
        )
        first = projects.read_page()
        self.assertEqual(first.next_cursor, "more")
        self.assertEqual(first.items[0].values, {"next_step": "Check the result"})
        last = projects.read_page(first.next_cursor)
        self.assertEqual((last.items, last.next_cursor), ((), None))
        self.assertEqual(gateway.call_args.args[1]["after"], "more")

    def test_find_issue_uses_content_identity_and_returns_multiple_matches(self):
        projects, _ = self.provider(
            board_result(),
            envelope(
                node={
                    "items": page(
                        [
                            item(draft=False),
                            item(draft=False, item_id="other", archived=True),
                        ]
                    )
                }
            ),
        )
        self.assertEqual(
            [ITEM_ID, "other"], [row.id for row in projects.find_issue(ISSUE_ID)]
        )

    def test_find_reports_later_partial_page_instead_of_partial_matches(self):
        for response in (
            {"errors": [{"message": "sensitive"}], "data": {"node": {}}},
            envelope(node={"items": page([item(item_id="other")], "repeat")}),
            envelope(node={"items": page([{"id": "other", "content": None}])}),
        ):
            with self.subTest(response=response):
                projects, gateway = self.provider(
                    board_result(),
                    envelope(node={"items": page([item()], "repeat")}),
                    response,
                )
                with self.assertRaises(ReadError) as caught:
                    projects.find_draft(MARKER)
                self.assertNotIn("sensitive", str(caught.exception))
                self.assertEqual(3, gateway.call_count)

    def test_add_draft_once_and_preserves_both_item_and_content_ids(self):
        projects, gateway = self.provider(
            board_result(),
            envelope(addProjectV2DraftIssue={"projectItem": item()}),
        )
        draft = projects.add_draft("Draft", f"PM-001\n{MARKER}")
        self.assertEqual(ITEM_ID, draft.id)
        self.assertEqual(DRAFT_ID, draft.content_id)
        self.assertIsNone(draft.url)
        self.assertEqual(
            {
                "input": {
                    "projectId": PROJECT_ID,
                    "title": "Draft",
                    "body": f"PM-001\n{MARKER}",
                }
            },
            gateway.call_args.args[1],
        )
        self.assertEqual(2, gateway.call_count)

    def test_dispatched_failure_is_uncertain_without_retry_or_sensitive_output(self):
        for result in (
            subprocess.TimeoutExpired("gh", 2, output="private-data"),
            {
                "data": {"addProjectV2DraftIssue": {"projectItem": item()}},
                "errors": [{"message": "private-data"}],
            },
            envelope(addProjectV2DraftIssue={"projectItem": None}),
            envelope(addProjectV2DraftIssue={"projectItem": item(draft=False)}),
        ):
            with self.subTest(result=result):
                projects, gateway = self.provider(board_result(), result)
                with self.assertRaises(MutationUncertain) as caught:
                    projects.add_draft("Draft", MARKER)
                self.assertNotIn("private-data", str(caught.exception))
                self.assertEqual(2, gateway.call_count)

    def test_resolve_and_add_issue_with_verified_identity(self):
        projects, gateway = self.provider(
            board_result(),
            envelope(repository={"issue": {"id": ISSUE_ID, "url": ISSUE_URL}}),
            board_result(),
            envelope(node={"__typename": "Issue", "id": ISSUE_ID, "url": ISSUE_URL}),
            envelope(addProjectV2ItemById={"item": item(draft=False)}),
        )
        linked = projects.add_issue(projects.resolve_issue(ISSUE_URL), expected_url=ISSUE_URL)
        self.assertEqual(
            (ITEM_ID, ISSUE_ID, ISSUE_URL), (linked.id, linked.content_id, linked.url)
        )
        self.assertEqual(
            {"input": {"projectId": PROJECT_ID, "contentId": ISSUE_ID}},
            gateway.call_args.args[1],
        )

    def test_rejects_noncanonical_or_redirected_issue_before_link(self):
        projects, gateway = self.provider(
            board_result(),
            envelope(repository={"issue": {"id": ISSUE_ID, "url": ISSUE_URL + "0"}}),
        )
        for url in (
            ISSUE_URL + "?token=synthetic",
            "https://other.example/example/repository/issues/8",
            "https://github.com/example/repository/pull/8",
        ):
            with self.assertRaises(ConfigurationError):
                projects.resolve_issue(url)
        gateway.assert_not_called()
        with self.assertRaises(ReadError):
            projects.resolve_issue(ISSUE_URL)
        self.assertEqual(2, gateway.call_count)
        projects, gateway = self.provider(
            board_result(), envelope(node={"__typename": "PullRequest"})
        )
        with self.assertRaises(ConfigurationError):
            projects.add_issue("PR_other", expected_url=ISSUE_URL)
        self.assertEqual(2, gateway.call_count)

    def test_link_preflight_rejects_same_issue_id_after_transfer(self):
        projects, gateway = self.provider(
            board_result(),
            envelope(repository={"issue": {"id": ISSUE_ID, "url": ISSUE_URL}}),
            board_result(),
            envelope(node={
                "__typename": "Issue", "id": ISSUE_ID, "url": "https://github.com/other/repository/issues/8",
            }),
        )
        content_id = projects.resolve_issue(ISSUE_URL)
        with self.assertRaises(ConfigurationError):
            projects.add_issue(content_id, expected_url=ISSUE_URL)
        self.assertEqual(4, gateway.call_count)
        self.assertFalse(any("mutation PMWrite" in call.args[0] for call in gateway.call_args_list))

    def test_get_item_paginates_and_reads_managed_values_on_both_content_types(self):
        for draft in (True, False):
            with self.subTest(draft=draft):
                first = [
                    field_value("next_step", "First"),
                    {"__typename": "ProjectV2ItemIssueFieldValue"},
                    {"__typename": "ProjectV2ItemFieldRepositoryValue"},
                ]
                last = [
                    field_value(
                        "state",
                        "En revisión",
                        value_type="SingleSelect",
                        response_key="name",
                        option_id="O_state_2",
                    )
                ]
                projects, gateway = self.provider(
                    board_result(),
                    envelope(node=item(draft=draft, values=first, after="next")),
                    envelope(node=item(draft=draft, values=last)),
                )
                result = projects.get_item(ITEM_ID)
                self.assertEqual(
                    {"next_step": "First", "state": "En revisión"}, result.values
                )
                self.assertEqual("next", gateway.call_args.args[1]["after"])

    def test_field_values_use_one_typed_mutation_followed_by_read_back(self):
        cases = [
            (
                "next_step",
                "Do this",
                field_value("next_step", "Do this"),
                {"text": "Do this"},
            ),
            (
                "followup_on",
                "2026-12-02",
                field_value(
                    "followup_on", "2026-12-02", value_type="Date", response_key="date"
                ),
                {"date": "2026-12-02"},
            ),
            (
                "state",
                "En revisión",
                field_value(
                    "state",
                    "En revisión",
                    value_type="SingleSelect",
                    response_key="name",
                    option_id="O_state_2",
                ),
                {"singleSelectOptionId": "O_state_2"},
            ),
            ("next_step", None, None, None),
        ]
        for key, value, response_value, gql_value in cases:
            with self.subTest(key=key, value=value):
                name = (
                    "updateProjectV2ItemFieldValue"
                    if response_value
                    else "clearProjectV2ItemFieldValue"
                )
                input_data = {
                    "projectId": PROJECT_ID,
                    "itemId": ITEM_ID,
                    "fieldId": "F_" + key,
                }
                if gql_value:
                    input_data["value"] = gql_value
                projects, gateway = self.provider(
                    board_result(),
                    envelope(node=item(draft=False)),
                    envelope(**{name: {"projectV2Item": item(draft=False)}}),
                    envelope(
                        node=item(
                            draft=False,
                            values=[response_value] if response_value else [],
                        )
                    ),
                )
                confirmed = projects.set_field(ITEM_ID, key, value)
                self.assertEqual(value, confirmed.values.get(key))
                self.assertIn(name, gateway.call_args_list[2].args[0])
                self.assertEqual(
                    {"input": input_data}, gateway.call_args_list[2].args[1]
                )
                self.assertEqual(4, gateway.call_count)

    def test_field_edit_refuses_other_project_and_reports_unconfirmed_value(self):
        detached = item()
        detached["project"] = {"id": "PVT_other"}
        projects, gateway = self.provider(board_result(), envelope(node=detached))
        with self.assertRaises(ReadError):
            projects.set_field(ITEM_ID, "next_step", "Check result")
        self.assertEqual(2, gateway.call_count)
        projects, gateway = self.provider(
            board_result(),
            envelope(node=item()),
            envelope(updateProjectV2ItemFieldValue={"projectV2Item": item()}),
            envelope(node=item(values=[field_value("next_step", "Other edit")])),
        )
        with self.assertRaises(MutationUncertain):
            projects.set_field(ITEM_ID, "next_step", "Check result")
        self.assertEqual(4, gateway.call_count)

    def test_field_edit_refuses_newer_preflight_observation(self):
        projects, gateway = self.provider(
            board_result(),
            envelope(node=item(values=[field_value("next_step", "Another writer")])),
        )
        expected = Item(ITEM_ID, DRAFT_ID, "DraftIssue", None, False)
        with self.assertRaises(ConcurrentEdit) as caught:
            projects.set_field(ITEM_ID, "next_step", "PM change", expected=expected)
        self.assertEqual(caught.exception.item.values["next_step"], "Another writer")
        self.assertEqual(2, gateway.call_count)

    def test_pre_dispatch_callback_runs_after_reads_without_sending_on_failure(self):
        projects, gateway = self.provider(board_result(), envelope(node=item()))

        def revoked():
            self.assertEqual(2, gateway.call_count)
            raise ConfigurationError("Authorization changed")

        with self.assertRaises(ConfigurationError):
            projects.set_field(ITEM_ID, "next_step", "Check result", before_send=revoked)
        self.assertEqual(2, gateway.call_count)
