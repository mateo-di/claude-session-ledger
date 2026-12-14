"""Unit and integration tests for the Linear tracking provider plugin."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

from pmflow.linear_provider import (
    CONFIRMED,
    DRAFT_CONTENT_TYPE,
    FREE_TIER_ISSUE_LIMIT,
    FREE_TIER_WARNING_THRESHOLD,
    INCOMPLETE,
    LINEAR_API_URL,
    STATE_NAMES,
    LinearConfig,
    LinearProject,
    LinearTracker,
    _http_graphql_request,
    parse_linear_config,
    parse_metadata,
    redact_secrets,
    render_description,
    validate_linear_destination,
)
from pmflow.task_policy import TaskPolicy, TrackingDestination
from pmflow.task_provider import (
    FIELDS,
    ConcurrentEdit,
    ConfigurationError,
    ItemUnavailable,
    MutationUncertain,
    ReadError,
    registered_providers,
)
from pmflow.task_store import TaskError, TaskStore
from pmflow.task_sync import TaskSync

PM = Path(__file__).resolve().parents[1] / "bin" / "pm"
REPO_ROOT = PM.parents[1]


def _default_states() -> list[dict[str, str]]:
    return [
        {"id": "st-todo", "name": "Todo", "type": "unstarted"},
        {"id": "st-progress", "name": "In Progress", "type": "started"},
        {"id": "st-review", "name": "In Review", "type": "started"},
        {"id": "st-blocked", "name": "Blocked", "type": "started"},
        {"id": "st-paused", "name": "Paused", "type": "backlog"},
        {"id": "st-done", "name": "Done", "type": "completed"},
        {"id": "st-canceled", "name": "Canceled", "type": "canceled"},
    ]


class _FakeLinearAPI:
    """In-memory Linear GraphQL API simulator for offline tests."""

    def __init__(
        self,
        *,
        team_id: str = "team-personal-1",
        team_key: str = "PER",
        team_name: str = "Personal",
        org_url_key: str = "mateo-ws",
        states: list[dict[str, str]] | None = None,
        expected_api_key: str = "lin_api_test_secret_12345",
        extra_workspace_active_issues: int = 0,
    ) -> None:
        self.team_id = team_id
        self.team_key = team_key
        self.team_name = team_name
        self.org_url_key = org_url_key
        self.states = list(states if states is not None else _default_states())
        self.expected_api_key = expected_api_key
        self.extra_workspace_active_issues = extra_workspace_active_issues

        self.issues: dict[str, dict[str, Any]] = {}
        self.projects: dict[str, dict[str, Any]] = {}
        self.project_updates: list[dict[str, Any]] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._issue_seq = 0
        self._project_seq = 0
        self._update_seq = 0

        self.fail_next_create_after_write = False
        self.fail_next_update_after_write = False
        self.inject_error: Exception | None = None
        self.inject_graphql_errors: list[dict[str, Any]] | None = None
        self.page_size_override: int | None = None

    def _state_by_id(self, state_id: str | None) -> dict[str, str]:
        for state in self.states:
            if state["id"] == state_id:
                return dict(state)
        return dict(self.states[0])

    def add_raw_issue(
        self,
        *,
        title: str,
        description: str = "",
        state_id: str | None = None,
        due_date: str | None = None,
        archived_at: str | None = None,
        completed_at: str | None = None,
        canceled_at: str | None = None,
        updated_at: str = "2026-12-14T10:00:00Z",
        project_id: str | None = None,
        priority: int = 0,
        team_id: str | None = None,
    ) -> dict[str, Any]:
        self._issue_seq += 1
        issue_id = f"lin-iss-{self._issue_seq}"
        identifier = f"{self.team_key}-{self._issue_seq}"
        state = self._state_by_id(state_id)
        project = self.projects.get(project_id) if project_id else None
        record = {
            "id": issue_id,
            "identifier": identifier,
            "title": title,
            "description": description,
            "url": f"https://linear.app/{self.org_url_key}/issue/{identifier}",
            "dueDate": due_date,
            "archivedAt": archived_at,
            "completedAt": completed_at,
            "canceledAt": canceled_at,
            "updatedAt": updated_at,
            "priority": priority,
            "state": state,
            "project": {"id": project["id"], "name": project["name"]} if project else None,
            "team": {"id": team_id or self.team_id},
        }
        self.issues[issue_id] = record
        return record

    def _paginate(self, items: list[dict[str, Any]], after: str | None, default_size: int) -> dict[str, Any]:
        size = self.page_size_override or default_size
        start = int(after) if after is not None else 0
        chunk = items[start : start + size]
        has_next = start + size < len(items)
        end_cursor = str(start + size) if has_next else None
        return {
            "pageInfo": {"hasNextPage": has_next, "endCursor": end_cursor},
            "nodes": chunk,
        }

    def __call__(self, query: str, variables: dict[str, Any], api_key: str) -> dict[str, Any]:
        self.calls.append((query.strip().splitlines()[0].strip(), dict(variables)))
        if self.inject_error is not None:
            err = self.inject_error
            self.inject_error = None
            raise err
        if self.inject_graphql_errors is not None:
            errs = self.inject_graphql_errors
            self.inject_graphql_errors = None
            return {"errors": errs}
        if api_key != self.expected_api_key:
            return {
                "errors": [
                    {
                        "message": "Authentication required",
                        "extensions": {"code": "AUTHENTICATION_ERROR"},
                    }
                ]
            }

        if "PMLinearVerify" in query:
            if variables.get("teamId") != self.team_id:
                return {
                    "errors": [
                        {
                            "message": "Entity not found: Team",
                            "extensions": {"code": "ENTITY_NOT_FOUND"},
                        }
                    ]
                }
            return {
                "data": {
                    "viewer": {"id": "usr-1", "name": "Mateo", "email": "mateo@example.test"},
                    "team": {
                        "id": self.team_id,
                        "key": self.team_key,
                        "name": self.team_name,
                        "organization": {
                            "id": "org-1",
                            "urlKey": self.org_url_key,
                            "name": "Mateo Workspace",
                        },
                        "states": {"nodes": list(self.states)},
                    },
                }
            }

        if "PMLinearActiveCount" in query:
            active_nodes = [{"id": iss["id"]} for iss in self.issues.values() if not iss["archivedAt"]]
            active_nodes.extend(
                {"id": f"other-ws-iss-{idx}"}
                for idx in range(self.extra_workspace_active_issues)
            )
            return {"data": {"issues": self._paginate(active_nodes, variables.get("after"), 100)}}

        if "PMLinearTeamIssues" in query:
            if variables.get("teamId") != self.team_id:
                return {"data": {"team": None}}
            include_archived = bool(variables.get("includeArchived", True))
            team_issues = [
                dict(iss)
                for iss in self.issues.values()
                if iss["team"]["id"] == self.team_id and (include_archived or not iss["archivedAt"])
            ]
            return {
                "data": {
                    "team": {
                        "issues": self._paginate(team_issues, variables.get("after"), 50),
                    }
                }
            }

        if "PMLinearIssue(" in query:
            issue = self.issues.get(variables["id"])
            return {"data": {"issue": dict(issue) if issue is not None else None}}

        if "PMLinearIssueCreate" in query:
            inp = variables["input"]
            created = self.add_raw_issue(
                title=inp["title"],
                description=inp.get("description", ""),
                state_id=inp.get("stateId"),
                due_date=inp.get("dueDate"),
                project_id=inp.get("projectId"),
                priority=inp.get("priority", 0),
                team_id=inp.get("teamId"),
            )
            if self.fail_next_create_after_write:
                self.fail_next_create_after_write = False
                raise ReadError("Simulated dropped connection after issueCreate")
            return {"data": {"issueCreate": {"success": True, "issue": dict(created)}}}

        if "PMLinearIssueUpdate" in query:
            issue = self.issues.get(variables["id"])
            if issue is None:
                return {"data": {"issueUpdate": {"success": False, "issue": None}}}
            inp = variables["input"]
            if "description" in inp:
                issue["description"] = inp["description"]
            if "stateId" in inp:
                issue["state"] = self._state_by_id(inp["stateId"])
            if "dueDate" in inp:
                issue["dueDate"] = inp["dueDate"]
            if self.fail_next_update_after_write:
                self.fail_next_update_after_write = False
                raise ReadError("Simulated dropped connection after issueUpdate")
            return {"data": {"issueUpdate": {"success": True, "issue": dict(issue)}}}

        if "PMLinearIssueArchive" in query:
            issue = self.issues.get(variables["id"])
            if issue is None:
                return {"data": {"issueArchive": {"success": False}}}
            issue["archivedAt"] = "2026-12-14T12:00:00Z"
            return {"data": {"issueArchive": {"success": True}}}

        if "PMLinearTeamProjects" in query:
            if variables.get("teamId") != self.team_id:
                return {"data": {"team": None}}
            projects = [dict(p) for p in self.projects.values()]
            return {
                "data": {
                    "team": {
                        "projects": self._paginate(projects, variables.get("after"), 50),
                    }
                }
            }

        if "PMLinearProjectCreate" in query:
            inp = variables["input"]
            self._project_seq += 1
            proj_id = f"lin-proj-{self._project_seq}"
            proj = {
                "id": proj_id,
                "name": inp["name"],
                "state": "planned",
                "url": f"https://linear.app/{self.org_url_key}/project/{proj_id}",
                "description": inp.get("description", ""),
                "summary": inp.get("summary", ""),
            }
            self.projects[proj_id] = proj
            return {"data": {"projectCreate": {"success": True, "project": dict(proj)}}}

        if "PMLinearProjectUpdateCreate" in query:
            inp = variables["input"]
            self._update_seq += 1
            upd = {
                "id": f"lin-upd-{self._update_seq}",
                "projectId": inp["projectId"],
                "body": inp["body"],
                "health": inp["health"],
                "url": f"https://linear.app/{self.org_url_key}/project/{inp['projectId']}/updates/{self._update_seq}",
                "createdAt": "2026-12-14T12:00:00Z",
            }
            self.project_updates.append(upd)
            return {"data": {"projectUpdateCreate": {"success": True, "projectUpdate": dict(upd)}}}

        raise AssertionError(f"Unhandled GraphQL query: {query}")


class LinearConfigAndSecurityTest(unittest.TestCase):
    def _route(self, **overrides: Any) -> TrackingDestination:
        base: dict[str, Any] = {
            "id": "linear-personal",
            "profile": "personal",
            "provider": "linear",
            "version": 1,
            "account": "mateo-ws",
            "target": "team-personal-1",
            "board_url": "https://linear.app/mateo-ws/team/PER/active",
            "options": {"api_key_env": "LINEAR_API_KEY"},
            "seal": "a" * 64,
        }
        base.update(overrides)
        return TrackingDestination(**base)

    def test_valid_destination_and_defaults(self):
        cfg = parse_linear_config(self._route(board_url=None, options={}))
        self.assertEqual(cfg.account, "mateo-ws")
        self.assertEqual(cfg.team_id, "team-personal-1")
        self.assertEqual(cfg.api_key_env, "LINEAR_API_KEY")
        self.assertEqual(cfg.auto_archive_days, 14)
        self.assertIsNone(cfg.board_url)
        self.assertEqual(dict(cfg.state_map), {})

    def test_rejects_secret_options_and_unknown_options(self):
        for secret_key in ("api_key", "token", "secret", "password", "linear_api_key", "auth_token"):
            with self.subTest(secret_key=secret_key):
                route = self._route(options={secret_key: "lin_api_should_never_be_in_toml"})
                with self.assertRaisesRegex(ValueError, "forbidden"):
                    validate_linear_destination(route)
                with self.assertRaises(ConfigurationError):
                    parse_linear_config(route)

        # Endpoint override or arbitrary unknown option is forbidden (SSRF protection)
        for bad_opt in ("endpoint", "api_url", "unknown_flag"):
            with self.subTest(bad_opt=bad_opt), self.assertRaisesRegex(ValueError, "Unknown Linear destination option"):
                validate_linear_destination(self._route(options={bad_opt: "https://evil.example"}))

    def test_validates_target_account_board_url_env_state_map_and_archive_days(self):
        with self.assertRaises(ValueError):
            validate_linear_destination(self._route(target=""))
        with self.assertRaises(ValueError):
            validate_linear_destination(self._route(account="   "))
        for bad_url in (
            "http://linear.app/ws/team/PER/active",
            "https://github.com/users/mateo/projects/1",
            "https://linear.app/ws/team/PER/active?token=1",
            "https://linear.app/ws/team/PER/active#frag",
        ):
            with self.subTest(bad_url=bad_url), self.assertRaises(ValueError):
                validate_linear_destination(self._route(board_url=bad_url))
        for bad_env in ("linear_api_key", "1LINEAR", "LINEAR-KEY", ""):
            with self.subTest(bad_env=bad_env), self.assertRaises(ValueError):
                validate_linear_destination(self._route(options={"api_key_env": bad_env}))
        with self.assertRaises(ValueError):
            validate_linear_destination(self._route(options={"state_map": {"nonexistent": "Todo"}}))
        with self.assertRaises(ValueError):
            validate_linear_destination(self._route(options={"state_map": {"pending": "   "}}))
        for bad_days in (0, -5, True, "14"):
            with self.subTest(bad_days=bad_days), self.assertRaises(ValueError):
                validate_linear_destination(self._route(options={"auto_archive_days": bad_days}))

    def test_missing_api_key_raises_configuration_error_without_secret(self):
        api = _FakeLinearAPI()
        tracker = LinearTracker(LinearConfig("mateo-ws", "team-personal-1", api_key_env="PM_TEST_LINEAR_KEY"), requester=api)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PM_TEST_LINEAR_KEY", None)
            with self.assertRaisesRegex(ConfigurationError, "environment variable is not set"):
                tracker.verify()

    def test_redact_secrets_strips_linear_keys_and_bearer_tokens(self):
        secret = "lin_api_SuperSecretToken_999"
        raw = f"Auth failed for {secret} with header Bearer eyJhbGciOi.secret.sig"
        redacted = redact_secrets(raw, extra_secret=secret)
        self.assertNotIn(secret, redacted)
        self.assertNotIn("eyJhbGciOi", redacted)
        self.assertIn("[REDACTED]", redacted)

        # Also verify tracker redacts secrets from transport/GraphQL errors
        api = _FakeLinearAPI(expected_api_key=secret)
        api.inject_error = OSError(f"Connection reset using {secret} and Bearer abc123.def456")
        tracker = LinearTracker(LinearConfig("mateo-ws", "team-personal-1"), requester=api)
        with patch.dict(os.environ, {"LINEAR_API_KEY": secret}), self.assertRaises(ReadError) as err:
            tracker.verify()
        self.assertNotIn(secret, str(err.exception))
        self.assertNotIn("abc123.def456", str(err.exception))

    def test_http_requester_uses_fixed_linear_url_and_classifies_http_errors(self):
        secret = "lin_api_http_secret_42"
        seen_requests: list[urllib.request.Request] = []

        class _FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self) -> bytes:
                return json.dumps({"data": {"viewer": {"id": "u1"}}}).encode("utf-8")

        def fake_urlopen(req: urllib.request.Request, timeout: int):
            seen_requests.append(req)
            self.assertEqual(req.full_url, LINEAR_API_URL)
            self.assertEqual(req.get_header("Authorization"), secret)
            self.assertEqual(timeout, 20)
            return _FakeResponse()

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = _http_graphql_request("query { viewer { id } }", {}, secret)
        self.assertEqual(res["data"]["viewer"]["id"], "u1")
        self.assertEqual(len(seen_requests), 1)

        # 401 -> ConfigurationError
        http_401 = urllib.error.HTTPError(LINEAR_API_URL, 401, "Unauthorized", {}, io.BytesIO(b"nope"))
        self.addCleanup(http_401.close)
        with patch("urllib.request.urlopen", side_effect=http_401), self.assertRaises(ConfigurationError) as err401:
            _http_graphql_request("query { viewer { id } }", {}, secret)
        self.assertNotIn(secret, str(err401.exception))

        # 500 -> ReadError
        http_500 = urllib.error.HTTPError(LINEAR_API_URL, 500, "Server Error", {}, io.BytesIO(b"boom"))
        self.addCleanup(http_500.close)
        with patch("urllib.request.urlopen", side_effect=http_500), self.assertRaises(ReadError):
            _http_graphql_request("query { viewer { id } }", {}, secret)

        # URLError with secret leaked in message -> redacted ReadError
        with (
            patch("urllib.request.urlopen", side_effect=urllib.error.URLError(f"proxy refused {secret}")),
            self.assertRaises(ReadError) as url_err,
        ):
            _http_graphql_request("query { viewer { id } }", {}, secret)
        self.assertNotIn(secret, str(url_err.exception))


class LinearMetadataAndStateResolutionTest(unittest.TestCase):
    def test_render_and_parse_metadata_preserves_user_body_and_markers(self):
        original = (
            "PM Flow task UUID: 11111111-1111-1111-1111-111111111111\n"
            "<!-- pm-flow:source:github:4:PVTI_abc -->\n"
            "User notes about architecture."
        )
        meta = {
            "task_key": "PM-7",
            "state": "Bloqueada",
            "next_step": "Wait for API key",
            "blocker": "Missing Linear key",
            "unblock": "Store key in keyring",
            "followup_on": "2026-12-17",
            "publication": CONFIRMED,
        }
        rendered = render_description(original, meta)
        self.assertTrue(rendered.startswith(original))
        self.assertIn("<!-- pm-flow:meta:v1\n", rendered)
        self.assertIn("**PM Flow** · `PM-7` · **Estado:** Bloqueada · **Seguimiento:** 2026-12-17", rendered)
        self.assertIn("- **Próximo paso:** Wait for API key", rendered)
        self.assertIn("- **Bloqueo:** Missing Linear key", rendered)
        self.assertIn("- **Desbloqueo:** Store key in keyring", rendered)
        self.assertEqual(parse_metadata(rendered), meta)

        # Updating metadata replaces only the PM Flow block and keeps user text intact
        meta2 = {**meta, "state": "En curso", "publication": INCOMPLETE}
        meta2.pop("blocker")
        meta2.pop("unblock")
        rerendered = render_description(rendered, meta2)
        self.assertTrue(rerendered.startswith(original))
        self.assertEqual(rerendered.count("<!-- pm-flow:meta:v1"), 1)
        self.assertEqual(parse_metadata(rerendered), meta2)
        self.assertNotIn("**Bloqueo:**", rerendered)

    def test_corrupted_metadata_raises_read_error(self):
        bad = "Intro\n\n<!-- pm-flow:meta:v1\n{not-json}\n-->"
        with self.assertRaises(ReadError):
            parse_metadata(bad)

    def test_verify_metadata_and_free_tier_thresholds(self):
        for count, warn, at_limit in (
            (199, False, False),
            (FREE_TIER_WARNING_THRESHOLD, True, False),
            (249, True, False),
            (FREE_TIER_ISSUE_LIMIT, True, True),
            (320, True, True),
        ):
            with self.subTest(count=count):
                api = _FakeLinearAPI(extra_workspace_active_issues=count)
                tracker = LinearTracker(LinearConfig("mateo-ws", "team-personal-1"), requester=api)
                with patch.dict(os.environ, {"LINEAR_API_KEY": api.expected_api_key}):
                    board = tracker.verify()
                self.assertEqual(board.id, "team-personal-1")
                self.assertEqual(board.url, "https://linear.app/mateo-ws/team/PER/active")
                self.assertTrue(board.can_update)
                self.assertEqual(set(board.fields), {*FIELDS, "publication"})
                self.assertEqual(board.metadata["team_key"], "PER")
                self.assertEqual(board.metadata["team_name"], "Personal")
                self.assertEqual(board.metadata["organization_url_key"], "mateo-ws")
                self.assertEqual(board.metadata["free_tier_limit"], 250)
                self.assertEqual(board.metadata["free_tier_warning"], warn)
                self.assertEqual(board.metadata["free_tier_at_limit"], at_limit)
                # Count is capped at 3 pages * 100 = 300
                self.assertEqual(board.metadata["active_issue_count"], min(count, 300))

    def test_state_resolution_custom_map_fallback_and_missing_states(self):
        # 1. Minimal 3-state Linear team falls back cleanly by type
        minimal_states = [
            {"id": "s-u", "name": "Ready", "type": "unstarted"},
            {"id": "s-s", "name": "Working", "type": "started"},
            {"id": "s-c", "name": "Shipped", "type": "completed"},
        ]
        api = _FakeLinearAPI(states=minimal_states)
        tracker = LinearTracker(LinearConfig("mateo-ws", "team-personal-1"), requester=api)
        with patch.dict(os.environ, {"LINEAR_API_KEY": api.expected_api_key}):
            board = tracker.verify()
            self.assertEqual(board.fields["state"].options["Pendiente"], "s-u")
            self.assertEqual(board.fields["state"].options["En curso"], "s-s")
            self.assertEqual(board.fields["state"].options["En revisión"], "s-s")
            self.assertEqual(board.fields["state"].options["Bloqueada"], "s-s")
            self.assertEqual(board.fields["state"].options["Pausada"], "s-u")
            self.assertEqual(board.fields["state"].options["Terminada"], "s-c")

            # Shared state ID does NOT cause false conflict when Linear stays in s-s
            raw = api.add_raw_issue(
                title="Shared state issue",
                description=render_description("Body", {"state": "En revisión", "publication": CONFIRMED}),
                state_id="s-s",
            )
            item = tracker.get_item(raw["id"])
            self.assertEqual(item.values["state"], "En revisión")

            # Moving to Shipped (s-c) DOES trigger observed state change to Terminada
            api.issues[raw["id"]]["state"] = {"id": "s-c", "name": "Shipped", "type": "completed"}
            moved = tracker.get_item(raw["id"])
            self.assertEqual(moved.values["state"], "Terminada")

        # 2. Explicit state_map rejects unknown configured state
        bad_cfg = LinearConfig("mateo-ws", "team-personal-1", state_map={"blocked": "Does Not Exist"})
        bad_tracker = LinearTracker(bad_cfg, requester=api)
        with (
            patch.dict(os.environ, {"LINEAR_API_KEY": api.expected_api_key}),
            self.assertRaisesRegex(ConfigurationError, "Does Not Exist"),
        ):
            bad_tracker.verify()

        # 3. Missing completed state type raises ConfigurationError
        broken_api = _FakeLinearAPI(states=[{"id": "s-u", "name": "Todo", "type": "unstarted"}])
        broken_tracker = LinearTracker(LinearConfig("mateo-ws", "team-personal-1"), requester=broken_api)
        with patch.dict(os.environ, {"LINEAR_API_KEY": broken_api.expected_api_key}), self.assertRaises(ConfigurationError):
            broken_tracker.verify()


class LinearTaskSyncEndToEndTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.personal = self.root / "personal"
        self.excluded = self.root / "excluded"
        self.repo = self.root / "repo"
        self.personal.mkdir()
        self.excluded.mkdir()
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        subprocess.run(
            ["git", "remote", "add", "origin", "https://github.com/example/repository.git"],
            cwd=self.repo,
            check=True,
        )
        self.config_home = self.root / "config"
        self.settings = self.config_home / "pm-flow" / "tasks.toml"
        self.settings.parent.mkdir(parents=True)
        self.api = _FakeLinearAPI(extra_workspace_active_issues=205)
        self._write_config()
        env = patch.dict(
            os.environ,
            {
                "XDG_CONFIG_HOME": str(self.config_home),
                "LINEAR_API_KEY": self.api.expected_api_key,
            },
        )
        env.start()
        self.addCleanup(env.stop)
        self.store = TaskStore(self.root / "state" / "tasks.sqlite3", now=lambda: date(2026, 12, 14))
        self.engine = TaskSync(
            self.store,
            providers=registered_providers(
                linear_factory=lambda cfg: LinearTracker(cfg, requester=self.api),
            ),
        )

    def _write_config(self, extra_options: str = "") -> None:
        self.settings.write_text(
            'destination = "linear-personal"\n'
            f'personal_roots = [{json.dumps(str(self.personal))}]\n'
            f'excluded_roots = [{json.dumps(str(self.excluded))}]\n'
            'categories = ["research"]\n'
            'allowed_links = []\n'
            '[[repositories]]\n'
            f'root = {json.dumps(str(self.repo))}\n'
            'remote = "github.com/example/repository"\n'
            '[[destinations]]\n'
            'id = "linear-personal"\n'
            'profile = "personal"\n'
            'provider = "linear"\n'
            'version = 1\n'
            'account = "mateo-ws"\n'
            'target = "team-personal-1"\n'
            'board_url = "https://linear.app/mateo-ws/team/PER/active"\n'
            '[destinations.options]\n'
            'api_key_env = "LINEAR_API_KEY"\n'
            'auto_archive_days = 14\n'
            f'{extra_options}'
        )

    def test_check_start_sync_update_audit_and_due_date(self):
        checked = self.engine.check()
        self.assertEqual(checked["provider"], "linear")
        self.assertEqual(checked["project_id"], "team-personal-1")
        self.assertEqual(checked["url"], "https://linear.app/mateo-ws/team/PER/active")
        self.assertTrue(checked["can_update"])
        self.assertEqual(set(checked["field_ids"]), {*FIELDS, "publication"})
        self.assertEqual(checked["provider_metadata"]["active_issue_count"], 205)
        self.assertTrue(checked["provider_metadata"]["free_tier_warning"])
        self.assertFalse(checked["provider_metadata"]["free_tier_at_limit"])

        policy = TaskPolicy.load()
        ctx = policy.context(self.personal, category="research")
        task = self.store.capture(
            **ctx.store_args(),
            origin=ctx.origin,
            project="research",
            title="Implement Linear provider",
            next_step="Write GraphQL transport",
        )
        self.store.set_modes(destination="linear-personal", sync_mode="manual")

        synced = self.engine.sync("personal", "linear-personal")["operations"][-1]
        self.assertEqual(synced["status"], "synced")
        item_id = synced["item_id"]
        raw = self.api.issues[item_id]
        self.assertEqual(raw["state"]["name"], "In Progress")
        self.assertEqual(raw["dueDate"], task["followup_on"])
        self.assertIn(f"PM Flow task UUID: {task['id']}", raw["description"])
        parsed = parse_metadata(raw["description"])
        self.assertEqual(parsed["task_key"], task["task_key"])
        self.assertEqual(parsed["state"], STATE_NAMES["in_progress"])
        self.assertEqual(parsed["followup_on"], task["followup_on"])
        self.assertEqual(parsed["publication"], CONFIRMED)

        # Update to in_review with evidence -> synced -> audit verified
        self.store.update(
            task["id"],
            **ctx.store_args(),
            origin=ctx.origin,
            changes={"state": "in_review", "evidence": "Unit tests green"},
        )
        res_review = self.engine.sync("personal", "linear-personal")["operations"][-1]
        self.assertEqual(res_review["status"], "synced")
        self.assertEqual(self.api.issues[item_id]["state"]["name"], "In Review")
        self.assertEqual(parse_metadata(self.api.issues[item_id]["description"])["evidence"], "Unit tests green")

        audit = self.engine.audit("personal", "linear-personal")
        self.assertEqual(audit["audited"][0]["status"], "verified")

        # Update to done -> sets closed_on and preserves followup_on / dueDate
        self.store.update(
            task["id"],
            **ctx.store_args(),
            origin=ctx.origin,
            changes={"state": "done", "evidence": "Merged and verified"},
        )
        res_done = self.engine.sync("personal", "linear-personal")["operations"][-1]
        self.assertEqual(res_done["status"], "synced")
        self.assertEqual(self.api.issues[item_id]["state"]["name"], "Done")
        self.assertEqual(parse_metadata(self.api.issues[item_id]["description"])["closed_on"], "2026-12-14")
        self.assertEqual(self.api.issues[item_id]["dueDate"], task["followup_on"])
        # Explicit clear of followup_on clears Linear dueDate
        tracker = LinearTracker(LinearConfig(account="mateo-ws", team_id="team-personal-1"), requester=self.api)
        current_item = tracker.get_item(item_id)
        cleared = tracker.set_field(item_id, "followup_on", None, expected=current_item)
        self.assertNotIn("followup_on", cleared.values)
        self.assertIsNone(self.api.issues[item_id]["dueDate"])

    def test_external_kanban_move_and_due_date_edit_trigger_conflict_and_reconcile(self):
        policy = TaskPolicy.load()
        ctx = policy.context(self.personal, category="research")
        task = self.store.capture(
            **ctx.store_args(),
            origin=ctx.origin,
            project="research",
            title="Track Kanban drift",
            next_step="Sync card to Linear",
        )
        self.store.set_modes(destination="linear-personal", sync_mode="manual")
        op = self.engine.sync("personal", "linear-personal")["operations"][-1]
        self.assertEqual(op["status"], "synced")
        item_id = op["item_id"]

        # Human drags card to Done in Linear Kanban UI
        self.api.issues[item_id]["state"] = {"id": "st-done", "name": "Done", "type": "completed"}

        drift = self.engine.audit("personal", "linear-personal")
        self.assertEqual(drift["audited"][0]["status"], "conflict")
        self.assertEqual(drift["audited"][0]["detail"], "remote_fields_changed")

        review = self.engine.reconcile(task["id"], "linear-personal")
        self.assertEqual(review["observed"]["state"], "Terminada")
        self.assertEqual(review["local"]["state"], "En curso")

        ack = self.engine.reconcile(task["id"], "linear-personal", keep_local=review["review_token"])
        self.assertEqual(ack["status"], "pending")

        resynced = self.engine.sync("personal", "linear-personal")["operations"][-1]
        self.assertEqual(resynced["status"], "synced")
        self.assertEqual(self.api.issues[item_id]["state"]["name"], "In Progress")

        # Human edits dueDate in Linear UI
        self.api.issues[item_id]["dueDate"] = "2026-12-31"
        due_drift = self.engine.audit("personal", "linear-personal")
        self.assertEqual(due_drift["audited"][0]["status"], "conflict")
        due_review = self.engine.reconcile(task["id"], "linear-personal")
        self.assertEqual(due_review["observed"]["followup_on"], "2026-12-31")
        self.engine.reconcile(task["id"], "linear-personal", keep_local=due_review["review_token"])
        self.assertEqual(self.engine.sync("personal", "linear-personal")["operations"][-1]["status"], "synced")
        self.assertEqual(self.api.issues[item_id]["dueDate"], task["followup_on"])

    def test_mutation_uncertain_on_create_recovers_via_find_draft_without_duplicates(self):
        policy = TaskPolicy.load()
        ctx = policy.context(self.personal, category="research")
        self.store.capture(
            **ctx.store_args(),
            origin=ctx.origin,
            project="research",
            title="Uncertain create recovery",
            next_step="Verify idempotent reconciliation",
        )
        self.store.set_modes(destination="linear-personal", sync_mode="manual")

        self.api.fail_next_create_after_write = True
        first = self.engine.sync("personal", "linear-personal")["operations"][-1]
        self.assertEqual(first["status"], "review")
        self.assertEqual(first["detail"], "mutation_uncertain")
        self.assertEqual(len(self.api.issues), 1)

        second = self.engine.sync("personal", "linear-personal")["operations"][-1]
        self.assertEqual(second["status"], "synced")
        self.assertEqual(len(self.api.issues), 1)

    def test_linked_github_issue_sync_and_audit(self):
        policy = TaskPolicy.load()
        ctx = policy.context(self.repo)
        issue_url = "https://github.com/example/repository/issues/42"
        self.store.capture(
            **ctx.store_args(),
            origin=ctx.origin,
            project="repo",
            title="Fix linked GitHub issue",
            next_step="Reproduce bug",
            issue_url=issue_url,
        )
        self.store.set_modes(destination="linear-personal", sync_mode="manual")

        synced = self.engine.sync("personal", "linear-personal")["operations"][-1]
        self.assertEqual(synced["status"], "synced")
        item_id = synced["item_id"]
        raw = self.api.issues[item_id]
        self.assertIn(f"<!-- pm-flow:linked-issue:{issue_url} -->", raw["description"])

        tracker = LinearTracker(LinearConfig("mateo-ws", "team-personal-1"), requester=self.api)
        item = tracker.get_item(item_id)
        self.assertEqual(item.content_type, "Issue")
        self.assertEqual(item.content_id, issue_url)
        self.assertEqual(item.url, issue_url)
        self.assertEqual(len(tracker.find_issue(issue_url)), 1)

        audit = self.engine.audit("personal", "linear-personal")
        self.assertEqual(audit["audited"][0]["status"], "verified")

    def test_missing_api_key_and_secret_in_toml_produce_linear_configuration_error(self):
        with patch.dict(os.environ, {"LINEAR_API_KEY": ""}):
            with self.assertRaises(TaskError) as err:
                self.engine.check()
            self.assertEqual(err.exception.code, "linear_configuration")

        self._write_config(extra_options='api_key = "lin_api_leaked_in_toml"\n')
        with self.assertRaises(TaskError) as secret_err:
            self.engine.check()
        self.assertEqual(secret_err.exception.code, "linear_configuration")


class LinearNativeExtensionsTest(unittest.TestCase):
    def setUp(self):
        self.api = _FakeLinearAPI()
        self.tracker = LinearTracker(LinearConfig("mateo-ws", "team-personal-1"), requester=self.api)
        env = patch.dict(os.environ, {"LINEAR_API_KEY": self.api.expected_api_key})
        env.start()
        self.addCleanup(env.stop)

    def test_ensure_project_is_idempotent_and_lists_projects(self):
        created = self.tracker.ensure_project("  PM Flow Migration  ", description="All personal work", summary="V1")
        self.assertIsInstance(created, LinearProject)
        self.assertEqual(created.name, "PM Flow Migration")
        self.assertEqual(len(self.api.projects), 1)

        # Case-insensitive and whitespace-trimmed reuse
        reused = self.tracker.ensure_project("pm flow migration")
        self.assertEqual(reused.id, created.id)
        self.assertEqual(len(self.api.projects), 1)

        listed = self.tracker.list_projects()
        self.assertEqual([p.id for p in listed], [created.id])

    def test_create_project_update_validates_health(self):
        proj = self.tracker.ensure_project("Daily Ops")
        for health in ("onTrack", "atRisk", "offTrack"):
            with self.subTest(health=health):
                upd = self.tracker.create_project_update(proj.id, f"Status: {health}", health=health)
                self.assertEqual(upd["health"], health)
                self.assertEqual(upd["body"], f"Status: {health}")
        self.assertEqual(len(self.api.project_updates), 3)

        with self.assertRaises(ConfigurationError):
            self.tracker.create_project_update(proj.id, "Bad health", health="green")

    def test_create_issue_find_by_source_marker_and_archive_operations(self):
        proj = self.tracker.ensure_project("Backlog Board")
        marker = "<!-- pm-flow:source:github:12:PVTI_999 -->"
        created = self.tracker.create_issue(
            "Migrated card",
            f"{marker}\nMigrated from GitHub Project #12",
            project_id=proj.id,
            state_name="in_progress",
            due_date="2026-12-20",
            priority=2,
        )
        self.assertEqual(created["project"]["id"], proj.id)
        self.assertEqual(created["state"]["name"], "In Progress")
        self.assertEqual(created["dueDate"], "2026-12-20")
        self.assertEqual(created["priority"], 2)

        # Archive it and confirm find_by_source_marker STILL finds archived issues (idempotent migration)
        self.assertTrue(self.tracker.archive_issue(created["id"]))
        found = self.tracker.find_by_source_marker(marker)
        self.assertEqual([node["id"] for node in found], [created["id"]])
        self.assertIsNotNone(found[0]["archivedAt"])

        # get_item on missing issue -> ItemUnavailable
        with self.assertRaises(ItemUnavailable):
            self.tracker.get_item("lin-iss-does-not-exist")

    def test_concurrent_edit_and_read_page(self):
        item = self.tracker.add_draft("Draft 1", "PM Flow task UUID: aaa")
        fetched = self.tracker.get_item(item.id)
        # Mutate remotely before set_field
        self.api.issues[item.id]["dueDate"] = "2026-12-25"
        with self.assertRaises(ConcurrentEdit) as err:
            self.tracker.set_field(item.id, "publication", INCOMPLETE, expected=fetched)
        self.assertEqual(err.exception.item.values["followup_on"], "2026-12-25")

        # read_page paginates across multiple pages
        self.tracker.add_draft("Draft 2", "PM Flow task UUID: bbb")
        self.api.page_size_override = 1
        page1 = self.tracker.read_page()
        self.assertEqual(len(page1.items), 1)
        self.assertIsNotNone(page1.next_cursor)
        page2 = self.tracker.read_page(page1.next_cursor)
        self.assertEqual(len(page2.items), 1)
        self.assertIsNone(page2.next_cursor)
        self.assertEqual(page1.items[0].content_type, DRAFT_CONTENT_TYPE)

    def test_archive_completed_respects_threshold_and_state_type(self):
        now = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)
        old_done = self.api.add_raw_issue(
            title="Old done",
            state_id="st-done",
            completed_at="2026-11-20T09:00:00Z",
        )
        old_canceled = self.api.add_raw_issue(
            title="Old canceled",
            state_id="st-canceled",
            canceled_at="2026-11-25T09:00:00Z",
        )
        recent_done = self.api.add_raw_issue(
            title="Recent done",
            state_id="st-done",
            completed_at="2026-12-10T09:00:00Z",
        )
        old_in_progress = self.api.add_raw_issue(
            title="Old active",
            state_id="st-progress",
            updated_at="2026-10-01T09:00:00Z",
        )
        already_archived = self.api.add_raw_issue(
            title="Already archived",
            state_id="st-done",
            completed_at="2026-10-01T09:00:00Z",
            archived_at="2026-11-01T00:00:00Z",
        )

        archived = self.tracker.archive_completed(older_than_days=14, now=now)
        self.assertEqual(set(archived), {old_done["id"], old_canceled["id"]})
        self.assertIsNotNone(self.api.issues[old_done["id"]]["archivedAt"])
        self.assertIsNotNone(self.api.issues[old_canceled["id"]]["archivedAt"])
        self.assertIsNone(self.api.issues[recent_done["id"]]["archivedAt"])
        self.assertIsNone(self.api.issues[old_in_progress["id"]]["archivedAt"])
        self.assertNotIn(already_archived["id"], archived)

    def test_mutation_uncertain_on_set_field_drop(self):
        item = self.tracker.add_draft("Drop update", "PM Flow task UUID: ccc")
        fetched = self.tracker.get_item(item.id)
        self.api.fail_next_update_after_write = True
        with self.assertRaises(MutationUncertain):
            self.tracker.set_field(item.id, "publication", INCOMPLETE, expected=fetched)


class LinearRegistryAndLazyImportTest(unittest.TestCase):
    def test_cli_providers_json_lists_github_and_linear(self):
        with tempfile.TemporaryDirectory() as tmp:
            clean_env = {
                key: value
                for key, value in os.environ.items()
                if not key.startswith(("PM_TASK_", "GIT_"))
            }
            clean_env.update(
                XDG_CONFIG_HOME=str(Path(tmp) / "missing-config"),
                PM_FLOW_DATA=str(Path(tmp) / "missing-state"),
            )
            res = subprocess.run(
                [str(PM), "task", "providers", "--json"],
                env=clean_env,
                cwd=tmp,
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        payload = json.loads(res.stdout)
        names = [entry["name"] for entry in payload["providers"]]
        self.assertEqual(names, ["github-projects", "linear"])

    def test_task_policy_and_default_registry_do_not_eagerly_import_linear_provider(self):
        script = (
            "import json, sys; "
            "sys.path.insert(0, sys.argv[1]); "
            "import pmflow.task_policy; "
            "from pmflow.task_provider import default_registry; "
            "default_registry(include_entry_points=False); "
            "print(json.dumps({"
            "'github': 'pmflow.github_projects' in sys.modules, "
            "'linear': 'pmflow.linear_provider' in sys.modules"
            "}))"
        )
        res = subprocess.run(
            [sys.executable, "-I", "-c", script, str(REPO_ROOT)],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(json.loads(res.stdout), {"github": False, "linear": False})


if __name__ == "__main__":
    unittest.main()
