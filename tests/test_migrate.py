"""Unit and integration tests for non-destructive GitHub Projects -> Linear migration."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from test_linear_provider import _FakeLinearAPI

from pmflow.linear_provider import (
    CONFIRMED,
    FREE_TIER_ISSUE_LIMIT,
    STATE_NAMES,
    LinearConfig,
    LinearTracker,
    parse_metadata,
)
from pmflow.migrate import (
    _assert_readonly_query,
    apply_github_to_linear,
    export_from_portfolio_snapshot,
    export_github_portfolio,
    plan_github_to_linear,
    source_marker,
)
from pmflow.task_provider import ConfigurationError, ReadError
from pmflow.task_store import TaskError

PM = Path(__file__).resolve().parents[1] / "bin" / "pm"
REPO_ROOT = PM.parents[1]


def _gql_text(val: str) -> dict[str, str]:
    return {"__typename": "ProjectV2ItemFieldTextValue", "text": val}


def _gql_date(val: str) -> dict[str, str]:
    return {"__typename": "ProjectV2ItemFieldDateValue", "date": val}


def _gql_select(name: str, option_id: str = "opt-1") -> dict[str, str]:
    return {"__typename": "ProjectV2ItemFieldSingleSelectValue", "optionId": option_id, "name": name}


class _FakeGitHubReadOnlyAPI:
    """In-memory fake GitHub GraphQL API recording every query for zero-mutation assertions."""

    def __init__(self, login: str, boards: dict[int, dict[str, Any]], *, page_size: int = 2) -> None:
        self.login = login
        self.boards = boards
        self.page_size = page_size
        self.queries: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        self.queries.append((query, dict(variables)))
        stripped = query.lstrip()
        if stripped.lower().startswith("mutation") or "\nmutation " in query.lower():
            raise AssertionError(f"Mutation sent to GitHub API: {query}")

        number = variables["number"]
        board = self.boards.get(number)
        if board is None:
            return {"data": {"viewer": {"login": self.login}, "user": {"projectV2": None}}}

        all_items = board["items"]
        after = variables.get("after")
        start = int(after) if after is not None else 0
        chunk = all_items[start : start + self.page_size]
        has_next = start + self.page_size < len(all_items)
        end_cursor = str(start + self.page_size) if has_next else None

        return {
            "data": {
                "viewer": {"login": self.login},
                "user": {
                    "projectV2": {
                        "id": board["id"],
                        "number": number,
                        "title": board["title"],
                        "url": board["url"],
                        "public": False,
                        "closed": False,
                        "owner": {"login": self.login},
                        "items": {
                            "pageInfo": {"hasNextPage": has_next, "endCursor": end_cursor},
                            "nodes": chunk,
                        },
                    }
                },
            }
        }


def _sample_export() -> dict[str, Any]:
    return {
        "version": 1,
        "source": "github-projects",
        "mode": "live-readonly",
        "exported_at": "2026-12-14T12:00:00Z",
        "login": "mdiloreto",
        "boards": [
            {
                "number": 1,
                "project_id": "PVT_board1",
                "title": "PM Flow Piloto",
                "url": "https://github.com/users/mdiloreto/projects/1",
                "items": [
                    {
                        "item_id": "PVTI_1",
                        "content_type": "DraftIssue",
                        "content_id": "DI_1",
                        "title": "Build Linear provider",
                        "body": "Original draft notes for Linear provider.",
                        "url": None,
                        "issue_state": None,
                        "values": {
                            "task_key": "PM-10",
                            "state": "En curso",
                            "next_step": "Wire GraphQL transport",
                            "started_on": "2026-12-10",
                            "progressed_on": "2026-12-14",
                            "followup_on": "2026-12-18",
                            "publication": "Confirmada",
                        },
                    },
                    {
                        "item_id": "PVTI_2",
                        "content_type": "Issue",
                        "content_id": "I_2",
                        "title": "Fix sync retry bug",
                        "body": "Linked GitHub issue body.",
                        "url": "https://github.com/mdiloreto/project-manager-flow/issues/42",
                        "issue_state": "OPEN",
                        "values": {
                            "task_key": "PM-11",
                            "state": "Bloqueada",
                            "next_step": "Wait for fixture review",
                            "blocker": "Needs upstream schema",
                            "unblock": "Schema merged",
                            "followup_on": "2026-12-20",
                            "publication": "Confirmada",
                        },
                    },
                ],
            },
            {
                "number": 2,
                "project_id": "PVT_board2",
                "title": "Infra Personal",
                "url": "https://github.com/users/mdiloreto/projects/2",
                "items": [
                    {
                        "item_id": "PVTI_3",
                        "content_type": "DraftIssue",
                        "content_id": "DI_3",
                        "title": "Rotate SSH keys",
                        "body": "",
                        "url": None,
                        "issue_state": None,
                        "values": {
                            "task_key": "INF-1",
                            "state": "Terminada",
                            "evidence": "All hosts rotated",
                            "started_on": "2026-12-01",
                            "closed_on": "2026-12-05",
                            "publication": "Confirmada",
                        },
                    },
                    {
                        "item_id": "PVTI_4",
                        "content_type": "DraftIssue",
                        "content_id": "DI_4",
                        "title": "Review backup alerts",
                        "body": "Check cron logs.",
                        "url": None,
                        "issue_state": None,
                        "values": {
                            "task_key": "INF-2",
                            "state": "Pausada",
                            "next_step": "Resume after travel",
                            "pause_reason": "Waiting on hardware",
                            "pause_review_on": "2026-12-28",
                            "publication": "Incompleta",
                        },
                    },
                ],
            },
        ],
    }


class GitHubExportTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.pin_dir = self.root / "pin"
        self.pin_dir.mkdir()
        self.portfolio_toml = self.root / "portfolio.toml"
        self.portfolio_toml.write_text(
            'version = 1\n'
            'login = "mdiloreto"\n'
            f'pin_cwd = {json.dumps(str(self.pin_dir))}\n'
            '[[destinations]]\n'
            'number = 1\n'
            'project_id = "PVT_board1"\n'
            '[[destinations]]\n'
            'number = 2\n'
            'project_id = "PVT_board2"\n',
            encoding="utf-8",
        )
        os.chmod(self.portfolio_toml, 0o600)

    def test_assert_readonly_query_rejects_mutations(self):
        _assert_readonly_query("  # comment\n  query Foo { viewer { login } }")
        for bad in (
            "mutation UpdateItem { updateProjectV2ItemFieldValue(input: {}) { clientMutationId } }",
            "query A { viewer { login } }\nmutation B { deleteProjectV2(input: {}) { clientMutationId } }",
            "",
        ):
            with self.subTest(bad=bad), self.assertRaises(ConfigurationError):
                _assert_readonly_query(bad)

    def test_export_github_portfolio_paginates_all_fields_and_sends_zero_mutations(self):
        boards = {
            1: {
                "id": "PVT_board1",
                "title": "PM Flow Piloto",
                "url": "https://github.com/users/mdiloreto/projects/1",
                "items": [
                    {
                        "id": "PVTI_1",
                        "isArchived": False,
                        "type": "DRAFT_ISSUE",
                        "content": {
                            "__typename": "DraftIssue",
                            "id": "DI_1",
                            "title": "Draft card 1",
                            "body": "Body 1",
                        },
                        "task_key": _gql_text("PM-1"),
                        "state": _gql_select("En curso"),
                        "next_step": _gql_text("Step 1"),
                        "blocker": None,
                        "unblock": None,
                        "pause_reason": None,
                        "evidence": _gql_text("PR pending"),
                        "started_on": _gql_date("2026-12-01"),
                        "progressed_on": _gql_date("2026-12-10"),
                        "followup_on": _gql_date("2026-12-15"),
                        "pause_review_on": None,
                        "closed_on": None,
                        "publication": _gql_select("Confirmada"),
                    },
                    {
                        "id": "PVTI_2",
                        "isArchived": False,
                        "type": "ISSUE",
                        "content": {
                            "__typename": "Issue",
                            "id": "I_2",
                            "title": "Issue card 2",
                            "body": "Issue body 2",
                            "url": "https://github.com/mdiloreto/repo/issues/99",
                            "state": "OPEN",
                        },
                        "task_key": _gql_text("PM-2"),
                        "state": _gql_select("Bloqueada"),
                        "next_step": _gql_text("Wait"),
                        "blocker": _gql_text("API token"),
                        "unblock": _gql_text("Token issued"),
                        "pause_reason": _gql_text("n/a"),
                        "evidence": None,
                        "started_on": None,
                        "progressed_on": None,
                        "followup_on": None,
                        "pause_review_on": _gql_date("2026-12-22"),
                        "closed_on": None,
                        "publication": _gql_select("Confirmada"),
                    },
                    {
                        "id": "PVTI_3",
                        "isArchived": False,
                        "type": "PULL_REQUEST",
                        "content": {
                            "__typename": "PullRequest",
                            "id": "PR_3",
                            "title": "PR card 3",
                            "body": "PR body 3",
                            "url": "https://github.com/mdiloreto/repo/pull/7",
                            "state": "MERGED",
                        },
                        "task_key": _gql_text("PM-3"),
                        "state": _gql_select("Terminada"),
                        "next_step": None,
                        "blocker": None,
                        "unblock": None,
                        "pause_reason": None,
                        "evidence": _gql_text("Merged"),
                        "started_on": None,
                        "progressed_on": None,
                        "followup_on": None,
                        "pause_review_on": None,
                        "closed_on": _gql_date("2026-12-12"),
                        "publication": _gql_select("Confirmada"),
                    },
                ],
            },
            2: {
                "id": "PVT_board2",
                "title": "Empty Board",
                "url": "https://github.com/users/mdiloreto/projects/2",
                "items": [],
            },
        }
        gh_api = _FakeGitHubReadOnlyAPI("mdiloreto", boards, page_size=2)
        out_path = self.root / "out" / "github-export.json"

        exported = export_github_portfolio(
            portfolio_config_path=self.portfolio_toml,
            graphql_runner=gh_api,
            output_path=out_path,
            exported_at="2026-12-14T12:34:56Z",
        )

        # Zero mutations sent; board 1 took 2 pages, board 2 took 1 page -> 3 read-only queries.
        self.assertEqual(len(gh_api.queries), 3)
        for query_text, _vars in gh_api.queries:
            self.assertTrue(query_text.lstrip().startswith("query "))
            self.assertNotIn("mutation", query_text.lower())

        self.assertEqual(exported["version"], 1)
        self.assertEqual(exported["source"], "github-projects")
        self.assertEqual(exported["mode"], "live-readonly")
        self.assertEqual(exported["login"], "mdiloreto")
        self.assertEqual(len(exported["boards"]), 2)

        b1 = exported["boards"][0]
        self.assertEqual(b1["title"], "PM Flow Piloto")
        self.assertEqual(len(b1["items"]), 3)
        self.assertEqual(b1["items"][0]["content_type"], "DraftIssue")
        self.assertEqual(b1["items"][0]["title"], "Draft card 1")
        self.assertEqual(b1["items"][0]["values"]["followup_on"], "2026-12-15")
        self.assertEqual(b1["items"][1]["content_type"], "Issue")
        self.assertEqual(b1["items"][1]["url"], "https://github.com/mdiloreto/repo/issues/99")
        self.assertEqual(b1["items"][1]["issue_state"], "OPEN")
        self.assertEqual(b1["items"][1]["values"]["blocker"], "API token")
        self.assertEqual(b1["items"][1]["values"]["pause_review_on"], "2026-12-22")
        self.assertEqual(b1["items"][2]["content_type"], "PullRequest")
        self.assertEqual(b1["items"][2]["values"]["closed_on"], "2026-12-12")

        # Output file written atomically with private 0600 permissions
        self.assertTrue(out_path.is_file())
        self.assertEqual(stat.S_IMODE(out_path.stat().st_mode), 0o600)
        self.assertEqual(json.loads(out_path.read_text(encoding="utf-8")), exported)

    def test_export_rejects_non_0600_portfolio_config(self):
        os.chmod(self.portfolio_toml, 0o644)
        gh_api = _FakeGitHubReadOnlyAPI("mdiloreto", {})
        with self.assertRaisesRegex(ConfigurationError, "0600"):
            export_github_portfolio(portfolio_config_path=self.portfolio_toml, graphql_runner=gh_api)
        self.assertEqual(gh_api.queries, [])

    def test_export_from_portfolio_snapshot_synthesizes_titles_and_skips_archived(self):
        snap_path = self.root / "portfolio.json"
        snap_path.write_text(
            json.dumps({
                "version": 1,
                "login": "mdiloreto",
                "boards": {
                    "PVT_5": {
                        "number": 5,
                        "items": {
                            "PVTI_a": {
                                "content_id": "I_1",
                                "issue": "https://github.com/mdiloreto/demo/issues/12",
                                "issue_state": "OPEN",
                                "values": {"task_key": "DM-1", "state": "En curso", "next_step": "Ship it"},
                            },
                            "PVTI_b": {
                                "content_id": "DI_2",
                                "values": {
                                    "state": "Pendiente",
                                    "next_step": "Prepare migration checklist with all boards verified",
                                },
                            },
                            "PVTI_c": {
                                "content_id": "DI_3",
                                "archived": True,
                                "values": {"task_key": "DM-3", "state": "Terminada"},
                            },
                            "PVTI_d": {
                                "content_id": "DI_4",
                                "missing": True,
                                "values": {"task_key": "DM-4", "state": "Pendiente"},
                            },
                        },
                    }
                },
            }),
            encoding="utf-8",
        )
        exported = export_from_portfolio_snapshot(snap_path)
        self.assertEqual(exported["mode"], "portfolio-snapshot")
        self.assertEqual(len(exported["boards"]), 1)
        board = exported["boards"][0]
        self.assertEqual(board["title"], "GitHub Project #5")
        self.assertEqual(len(board["items"]), 2)
        self.assertEqual(board["items"][0]["title"], "DM-1: mdiloreto/demo#12")
        self.assertEqual(board["items"][0]["content_type"], "Issue")
        self.assertEqual(board["items"][1]["title"], "Prepare migration checklist with all boards verified")
        self.assertEqual(board["items"][1]["content_type"], "DraftIssue")


class MigrationPlanTest(unittest.TestCase):
    def test_plan_counts_archive_done_skip_done_and_valid_toml_snippet(self):
        exported = _sample_export()

        # Default: all 4 items active (including done)
        plan_default = plan_github_to_linear(
            exported,
            team_id="team-personal-1",
            account="mateo-ws",
            existing_linear_active=10,
        )
        self.assertTrue(plan_default["dry_run"])
        self.assertEqual(plan_default["boards_total"], 2)
        self.assertEqual(len(plan_default["projects_to_ensure"]), 2)
        self.assertEqual(plan_default["items_total"], 4)
        self.assertEqual(plan_default["items_to_create"], 4)
        self.assertEqual(plan_default["items_to_create_active"], 4)
        self.assertEqual(plan_default["items_to_archive_after_create"], 0)
        self.assertEqual(plan_default["items_skipped_done"], 0)
        self.assertEqual(plan_default["items_skipped_existing"], 0)
        self.assertEqual(plan_default["projected_active_issues"], 14)
        self.assertFalse(plan_default["exceeds_free_tier_limit"])
        self.assertEqual(
            plan_default["counts_by_state"],
            {"pending": 0, "in_progress": 1, "in_review": 0, "blocked": 1, "paused": 1, "done": 1},
        )

        # Valid TOML snippet parseable by tomllib
        parsed_toml = tomllib.loads(plan_default["tasks_toml_snippet"])
        self.assertEqual(parsed_toml["destination"], "linear-personal")
        self.assertEqual(parsed_toml["destinations"][0]["provider"], "linear")
        self.assertEqual(parsed_toml["destinations"][0]["target"], "team-personal-1")
        self.assertEqual(parsed_toml["destinations"][0]["account"], "mateo-ws")
        self.assertEqual(parsed_toml["destinations"][0]["options"]["api_key_env"], "LINEAR_API_KEY")

        # --archive-done: 4 created, 3 remain active, 1 archived after create
        plan_archive = plan_github_to_linear(
            exported,
            team_id="team-personal-1",
            existing_linear_active=10,
            archive_done=True,
        )
        self.assertEqual(plan_archive["items_to_create"], 4)
        self.assertEqual(plan_archive["items_to_create_active"], 3)
        self.assertEqual(plan_archive["items_to_archive_after_create"], 1)
        self.assertEqual(plan_archive["projected_active_issues"], 13)

        # --skip-done: 3 created, 1 skipped done
        plan_skip = plan_github_to_linear(
            exported,
            team_id="team-personal-1",
            existing_linear_active=10,
            skip_done=True,
        )
        self.assertEqual(plan_skip["items_to_create"], 3)
        self.assertEqual(plan_skip["items_to_create_active"], 3)
        self.assertEqual(plan_skip["items_skipped_done"], 1)
        self.assertEqual(plan_skip["projected_active_issues"], 13)

        # Mutually exclusive flags raise TaskError
        with self.assertRaises(TaskError) as err:
            plan_github_to_linear(exported, team_id="team-personal-1", archive_done=True, skip_done=True)
        self.assertEqual(err.exception.code, "invalid_options")

    def test_plan_detects_free_tier_limit_and_unknown_states(self):
        exported = _sample_export()
        exported["boards"][0]["items"][0]["values"]["state"] = "Mystery Status"
        plan = plan_github_to_linear(
            exported,
            team_id="team-personal-1",
            existing_linear_active=FREE_TIER_ISSUE_LIMIT - 2,
        )
        self.assertEqual(plan["projected_active_issues"], FREE_TIER_ISSUE_LIMIT + 2)
        self.assertTrue(plan["exceeds_free_tier_limit"])
        self.assertEqual(plan["counts_by_state"]["pending"], 1)
        self.assertTrue(any("Mystery Status" in w for w in plan["warnings"]))
        self.assertTrue(any("exceed Linear Free tier limit" in w for w in plan["warnings"]))


class MigrationApplyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.manifest_path = self.root / "state" / "migration-github-to-linear.json"
        self.api = _FakeLinearAPI()
        self.tracker = LinearTracker(
            LinearConfig(account="mateo-ws", team_id="team-personal-1"),
            requester=self.api,
        )
        env = patch.dict(os.environ, {"LINEAR_API_KEY": self.api.expected_api_key})
        env.start()
        self.addCleanup(env.stop)

    def test_dry_run_makes_zero_linear_writes(self):
        result = apply_github_to_linear(
            _sample_export(),
            self.tracker,
            self.manifest_path,
            dry_run=True,
        )
        self.assertTrue(result["dry_run"])
        self.assertEqual(len(self.api.projects), 0)
        self.assertEqual(len(self.api.issues), 0)
        self.assertEqual(len(self.api.calls), 0)
        self.assertFalse(self.manifest_path.exists())

    def test_apply_creates_projects_issues_metadata_and_is_idempotent_with_and_without_manifest(self):
        exported = _sample_export()
        first = apply_github_to_linear(
            exported,
            self.tracker,
            self.manifest_path,
            archive_done=True,
            dry_run=False,
        )
        self.assertFalse(first["dry_run"])
        self.assertEqual(first["projects_ensured"], 2)
        self.assertEqual(first["created"], 4)
        self.assertEqual(first["archived"], 1)
        self.assertEqual(first["skipped_existing"], 0)
        self.assertEqual(first["skipped_done"], 0)
        self.assertEqual(first["active_issue_count_before"], 0)
        self.assertEqual(first["projected_active_issues"], 3)
        self.assertEqual(len(self.api.projects), 2)
        self.assertEqual(len(self.api.issues), 4)

        # Manifest permissions are strictly 0600
        self.assertEqual(stat.S_IMODE(self.manifest_path.stat().st_mode), 0o600)
        manifest_data = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(len(manifest_data["items"]), 4)
        self.assertEqual(len(manifest_data["projects"]), 2)

        # Verify created issues: states, dueDate, GitHub origin, markers, and parse_metadata()
        issues_by_title = {iss["title"]: iss for iss in self.api.issues.values()}
        iss1 = issues_by_title["Build Linear provider"]
        self.assertEqual(iss1["state"]["name"], "In Progress")
        self.assertEqual(iss1["dueDate"], "2026-12-18")
        self.assertIsNone(iss1["archivedAt"])
        self.assertIn("Origen GitHub: Project #1 (PM Flow Piloto)", iss1["description"])
        self.assertIn(source_marker(1, "PVTI_1"), iss1["description"])
        meta1 = parse_metadata(iss1["description"])
        self.assertEqual(meta1["task_key"], "PM-10")
        self.assertEqual(meta1["state"], STATE_NAMES["in_progress"])
        self.assertEqual(meta1["next_step"], "Wire GraphQL transport")
        self.assertEqual(meta1["followup_on"], "2026-12-18")
        self.assertEqual(meta1["publication"], CONFIRMED)

        iss2 = issues_by_title["Fix sync retry bug"]
        self.assertEqual(iss2["state"]["name"], "Blocked")
        self.assertIn("<!-- pm-flow:linked-issue:https://github.com/mdiloreto/project-manager-flow/issues/42 -->", iss2["description"])
        meta2 = parse_metadata(iss2["description"])
        self.assertEqual(meta2["blocker"], "Needs upstream schema")
        self.assertEqual(meta2["unblock"], "Schema merged")

        # Done item was archived via issueArchive so active count stays low!
        iss3 = issues_by_title["Rotate SSH keys"]
        self.assertEqual(iss3["state"]["name"], "Done")
        self.assertIsNotNone(iss3["archivedAt"])
        active_in_linear = [iss for iss in self.api.issues.values() if not iss["archivedAt"]]
        self.assertEqual(len(active_in_linear), 3)

        # Second run WITH manifest -> 0 new projects, 0 new issues
        second = apply_github_to_linear(
            exported,
            self.tracker,
            self.manifest_path,
            archive_done=True,
            dry_run=False,
        )
        self.assertEqual(second["created"], 0)
        self.assertEqual(second["archived"], 0)
        self.assertEqual(second["skipped_existing"], 4)
        self.assertEqual(len(self.api.projects), 2)
        self.assertEqual(len(self.api.issues), 4)

        # Delete manifest completely and run a THIRD time -> remote find_by_source_marker prevents ALL duplicates (including archived!)
        self.manifest_path.unlink()
        third = apply_github_to_linear(
            exported,
            self.tracker,
            self.manifest_path,
            archive_done=True,
            dry_run=False,
        )
        self.assertEqual(third["created"], 0)
        self.assertEqual(third["archived"], 0)
        self.assertEqual(third["skipped_existing"], 4)
        self.assertEqual(len(self.api.projects), 2)
        self.assertEqual(len(self.api.issues), 4)
        rebuilt = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(len(rebuilt["items"]), 4)
        self.assertTrue(rebuilt["items"]["2:PVTI_3"]["archived"])

    def test_resumability_after_midway_failure_persists_progress_and_avoids_duplicates(self):
        exported = _sample_export()
        create_calls = 0
        original_call = self.api.__call__

        def fail_on_second_create(query: str, variables: dict[str, Any], api_key: str) -> dict[str, Any]:
            nonlocal create_calls
            if "PMLinearIssueCreate" in query:
                create_calls += 1
                if create_calls == 2:
                    raise ReadError("Simulated transient network outage before item 2")
            return original_call(query, variables, api_key)

        flaky_tracker = LinearTracker(
            LinearConfig(account="mateo-ws", team_id="team-personal-1"),
            requester=fail_on_second_create,
        )
        with self.assertRaises(ReadError):
            apply_github_to_linear(exported, flaky_tracker, self.manifest_path, dry_run=False)

        # Item 1 persisted atomically in manifest before failure on item 2
        self.assertEqual(len(self.api.issues), 1)
        partial = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(list(partial["items"].keys()), ["1:PVTI_1"])

        # Resume with healthy tracker -> creates items 2..4 with zero duplicates
        resumed = apply_github_to_linear(exported, self.tracker, self.manifest_path, dry_run=False)
        self.assertEqual(resumed["created"], 3)
        self.assertEqual(resumed["skipped_existing"], 1)
        self.assertEqual(len(self.api.issues), 4)

    def test_resumability_after_uncertain_write_adopts_without_duplicate(self):
        exported = _sample_export()
        self.api.fail_next_create_after_write = True
        with self.assertRaises(ReadError):
            apply_github_to_linear(exported, self.tracker, self.manifest_path, dry_run=False)

        # Item 1 exists remotely in Linear, NOT yet in manifest
        self.assertEqual(len(self.api.issues), 1)
        partial = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(partial["items"], {})

        # Retry adopts item 1 via find_by_source_marker and creates only items 2..4
        resumed = apply_github_to_linear(exported, self.tracker, self.manifest_path, dry_run=False)
        self.assertEqual(resumed["created"], 3)
        self.assertEqual(resumed["skipped_existing"], 1)
        self.assertEqual(len(self.api.issues), 4)

    def test_free_tier_guard_blocks_before_any_write_and_allows_override(self):
        api_near_limit = _FakeLinearAPI(extra_workspace_active_issues=FREE_TIER_ISSUE_LIMIT - 3)
        tracker = LinearTracker(
            LinearConfig(account="mateo-ws", team_id="team-personal-1"),
            requester=api_near_limit,
        )
        exported = _sample_export()  # 4 items total (3 active + 1 done)

        # Default (4 active): 247 + 4 = 251 > 250 -> fails closed with ZERO writes
        with self.assertRaises(TaskError) as err:
            apply_github_to_linear(exported, tracker, self.manifest_path, dry_run=False)
        self.assertEqual(err.exception.code, "free_tier_limit_exceeded")
        self.assertEqual(len(api_near_limit.projects), 0)
        self.assertEqual(len(api_near_limit.issues), 0)

        # With --archive-done: 247 + 3 = 250 <= 250 -> succeeds!
        ok_archived = apply_github_to_linear(
            exported,
            tracker,
            self.manifest_path,
            archive_done=True,
            dry_run=False,
        )
        self.assertEqual(ok_archived["created"], 4)
        self.assertEqual(ok_archived["archived"], 1)
        self.assertEqual(ok_archived["projected_active_issues"], FREE_TIER_ISSUE_LIMIT)

        # Over limit with explicit allow_over_free_limit=True -> succeeds
        api_over = _FakeLinearAPI(extra_workspace_active_issues=FREE_TIER_ISSUE_LIMIT)
        tracker_over = LinearTracker(
            LinearConfig(account="mateo-ws", team_id="team-personal-1"),
            requester=api_over,
        )
        manifest2 = self.root / "state" / "manifest2.json"
        allowed = apply_github_to_linear(
            exported,
            tracker_over,
            manifest2,
            allow_over_free_limit=True,
            dry_run=False,
        )
        self.assertEqual(allowed["created"], 4)
        self.assertEqual(len(api_over.issues), 4)

    def test_apply_skip_done_skips_completed_items_and_notes_in_project_description(self):
        exported = _sample_export()
        result = apply_github_to_linear(
            exported,
            self.tracker,
            self.manifest_path,
            skip_done=True,
            dry_run=False,
        )
        self.assertEqual(result["created"], 3)
        self.assertEqual(result["archived"], 0)
        self.assertEqual(result["skipped_done"], 1)
        self.assertEqual(len(self.api.issues), 3)
        self.assertNotIn("Rotate SSH keys", {iss["title"] for iss in self.api.issues.values()})
        infra_proj = next(p for p in self.api.projects.values() if p["name"] == "Infra Personal")
        self.assertIn("--skip-done", infra_proj["description"])


class MigrationCLISmokeAndLazyImportTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.state_dir = self.root / "state"
        self.state_dir.mkdir()
        self.env = {
            **os.environ,
            "PM_FLOW_DATA": str(self.state_dir),
            "XDG_CONFIG_HOME": str(self.root / "config"),
        }

    def test_cli_export_from_snapshot_plan_and_dry_run_apply(self):
        snap_path = self.root / "portfolio.json"
        snap_path.write_text(
            json.dumps({
                "version": 1,
                "login": "mdiloreto",
                "boards": {
                    "PVT_10": {
                        "number": 10,
                        "items": {
                            "PVTI_1": {
                                "content_id": "DI_1",
                                "values": {
                                    "task_key": "OPS-1",
                                    "state": "En curso",
                                    "next_step": "Verify CLI smoke test",
                                },
                            },
                            "PVTI_2": {
                                "content_id": "DI_2",
                                "values": {
                                    "task_key": "OPS-2",
                                    "state": "Terminada",
                                    "evidence": "Done",
                                },
                            },
                        },
                    }
                },
            }),
            encoding="utf-8",
        )
        export_path = self.root / "exported.json"
        manifest_path = self.root / "manifest.json"

        # 1. Export from offline snapshot via CLI
        res_exp = subprocess.run(
            [
                str(PM),
                "migrate",
                "github-to-linear",
                "export",
                "--from-portfolio-snapshot",
                str(snap_path),
                "--output",
                str(export_path),
                "--json",
            ],
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_exp.returncode, 0, res_exp.stderr)
        exp_payload = json.loads(res_exp.stdout)
        self.assertTrue(exp_payload["ok"])
        self.assertEqual(exp_payload["mode"], "portfolio-snapshot")
        self.assertEqual(len(exp_payload["boards"]), 1)
        self.assertTrue(export_path.is_file())
        self.assertEqual(stat.S_IMODE(export_path.stat().st_mode), 0o600)

        # 2. Plan via CLI
        res_plan = subprocess.run(
            [
                str(PM),
                "migrate",
                "github-to-linear",
                "plan",
                "--source",
                str(export_path),
                "--team-id",
                "team-cli-1",
                "--account",
                "mateo-ws",
                "--archive-done",
                "--manifest",
                str(manifest_path),
                "--json",
            ],
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_plan.returncode, 0, res_plan.stderr)
        plan_payload = json.loads(res_plan.stdout)
        self.assertTrue(plan_payload["ok"])
        self.assertTrue(plan_payload["dry_run"])
        self.assertEqual(plan_payload["items_to_create"], 2)
        self.assertEqual(plan_payload["items_to_create_active"], 1)
        self.assertEqual(plan_payload["items_to_archive_after_create"], 1)
        parsed_snippet = tomllib.loads(plan_payload["tasks_toml_snippet"])
        self.assertEqual(parsed_snippet["destinations"][0]["target"], "team-cli-1")

        # 3. Apply WITHOUT --apply runs as safe dry-run even without LINEAR_API_KEY
        env_no_key = {k: v for k, v in self.env.items() if k != "LINEAR_API_KEY"}
        res_dry = subprocess.run(
            [
                str(PM),
                "migrate",
                "github-to-linear",
                "apply",
                "--source",
                str(export_path),
                "--team-id",
                "team-cli-1",
                "--manifest",
                str(manifest_path),
                "--json",
            ],
            env=env_no_key,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_dry.returncode, 0, res_dry.stderr)
        dry_payload = json.loads(res_dry.stdout)
        self.assertTrue(dry_payload["ok"])
        self.assertTrue(dry_payload["dry_run"])
        self.assertFalse(manifest_path.exists())

    def test_commands_and_pm_resolve_do_not_eagerly_import_migrate_or_linear_provider(self):
        probe = (
            "import argparse, sys\n"
            "from pmflow import commands\n"
            "parser = argparse.ArgumentParser()\n"
            "sub = parser.add_subparsers(dest='command', required=True)\n"
            "commands.register(sub)\n"
            "args = parser.parse_args(['resolve', '--json'])\n"
            "args.func(args)\n"
            "assert 'pmflow.migrate' not in sys.modules, 'pmflow.migrate eagerly imported!'\n"
            "assert 'pmflow.linear_provider' not in sys.modules, 'pmflow.linear_provider eagerly imported!'\n"
        )
        res = subprocess.run(
            [sys.executable, "-c", probe],
            cwd=str(REPO_ROOT),
            env={**self.env, "PYTHONPATH": str(REPO_ROOT)},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)


if __name__ == "__main__":
    unittest.main()
