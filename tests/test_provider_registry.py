"""Unit and integration tests for the scalable tracking provider plugin architecture."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest.mock import patch

from pmflow.task_policy import TaskPolicy, TrackingDestination
from pmflow.task_provider import (
    CANONICAL_CAPABILITIES,
    CONTRACT_VERSION,
    PROVIDER_ENTRY_POINT_GROUP,
    Board,
    ConcurrentEdit,
    ConfigurationError,
    Item,
    ItemPage,
    MutationUncertain,
    ProjectField,
    ProviderConnection,
    ProviderPlugin,
    ProviderRegistry,
    ReadError,
    default_registry,
    destination_signature,
    registered_providers,
)
from pmflow.task_store import STATES, TaskError, TaskStore
from pmflow.task_sync import TaskSync

PM = Path(__file__).resolve().parents[1] / "bin" / "pm"
REPO_ROOT = PM.parents[1]


class _FakeEntryPoint:
    def __init__(self, name: str, loader):
        self.name = name
        self._loader = loader
        self.loaded = False

    def load(self):
        self.loaded = True
        return self._loader()


class _MockAcmeTransport:
    """In-memory TrackingTransport using a non-GitHub draft_content_type ('AcmeIssue')."""

    def __init__(
        self,
        board_id: str = "acme-team-1",
        url: str = "https://acme.example.test/boards/1",
        metadata: dict[str, object] | None = None,
    ) -> None:
        self.board_id = board_id
        self.url = url
        self.metadata = dict(metadata or {})
        self.can_update = True
        self.items: dict[str, Item] = {}
        self.bodies: dict[str, str] = {}
        self.calls: list[tuple[str, object]] = []
        self.fail_verify: Exception | None = None
        self.fail_write: Exception | None = None
        self.lose_create_once = False

    def verify(self) -> Board:
        if self.fail_verify is not None:
            raise self.fail_verify
        fields = {
            "state": ProjectField("acme:state", "SINGLE_SELECT", {"Open": "s1"}),
        }
        return Board(self.board_id, self.url, fields, self.can_update, metadata=self.metadata)

    def read_page(self, cursor: str | None = None) -> ItemPage:
        return ItemPage(tuple(self.get_item(key) for key in self.items), None)

    def get_item(self, item_id: str) -> Item:
        item = self.items[item_id]
        return replace(item, values=dict(item.values))

    def find_draft(self, marker: str) -> tuple[Item, ...]:
        return tuple(
            self.get_item(item_id)
            for item_id, body in self.bodies.items()
            if marker in body.splitlines()
        )

    def find_issue(self, content_id: str) -> tuple[Item, ...]:
        return tuple(item for item in self.items.values() if item.content_id == content_id)

    def resolve_issue(self, url: str) -> str:
        raise ConfigurationError("Acme does not support GitHub issue links")

    def add_draft(self, title: str, body: str, *, before_send=None) -> Item:
        if before_send is not None:
            before_send()
        self.calls.append(("create_draft", title))
        if self.fail_write is not None:
            raise self.fail_write
        index = len(self.items) + 1
        item = Item(
            id=f"acme-item-{index}",
            content_id=f"ACME-{index}",
            content_type="AcmeIssue",
            url=f"{self.url}/issues/ACME-{index}",
            archived=False,
        )
        self.items[item.id] = item
        self.bodies[item.id] = body
        if self.lose_create_once:
            self.lose_create_once = False
            raise MutationUncertain("Simulated lost create response")
        return self.get_item(item.id)

    def add_issue(self, content_id: str, *, expected_url: str, before_send=None) -> Item:
        raise ConfigurationError("Acme does not support GitHub issue links")

    def set_field(self, item_id: str, field: str, value: str | None, *, expected: Item, before_send=None) -> Item:
        current = self.get_item(item_id)
        if current.fingerprint != expected.fingerprint:
            raise ConcurrentEdit(current)
        if before_send is not None:
            before_send()
        self.calls.append((field, value))
        if self.fail_write is not None:
            raise self.fail_write
        values = dict(current.values)
        if value is None:
            values.pop(field, None)
        else:
            values[field] = value
        updated = replace(current, values=values)
        self.items[item_id] = updated
        return self.get_item(item_id)


def _dummy_connect(route: TrackingDestination, excluded_roots: tuple[Path, ...]) -> ProviderConnection:
    raise AssertionError("connect should not be called in registry unit tests")


class ProviderRegistryTest(unittest.TestCase):
    def test_register_duplicate_replace_validation_and_describe(self):
        registry = ProviderRegistry()
        plugin_v1 = ProviderPlugin(
            version=CONTRACT_VERSION,
            connect=_dummy_connect,
            name="acme",
            description="Acme issue tracker",
            capabilities=frozenset({"write", "read", "draft"}),
            error_prefix="acme",
        )
        registry.register("acme", plugin_v1, source="custom")
        self.assertIs(registry.get("acme"), plugin_v1)
        self.assertIsNone(registry.get("unknown"))
        self.assertEqual(registry.names(), ("acme",))
        self.assertEqual(registry.as_dict(), {"acme": plugin_v1})

        with self.assertRaisesRegex(ValueError, "already registered"):
            registry.register("acme", plugin_v1)

        plugin_replaced = ProviderPlugin(
            version=CONTRACT_VERSION,
            connect=_dummy_connect,
            name="acme",
            description="Acme tracker v2",
            capabilities=frozenset({"read", "projects"}),
            error_prefix="acme2",
        )
        registry.register("acme", plugin_replaced, replace=True, source="override")
        self.assertIs(registry.get("acme"), plugin_replaced)

        other = ProviderPlugin(version=1, connect=_dummy_connect)
        registry.register("alpha_1", other, source="builtin")
        self.assertEqual(registry.names(), ("acme", "alpha_1"))
        self.assertEqual(
            registry.describe(),
            [
                {
                    "name": "acme",
                    "version": 1,
                    "description": "Acme tracker v2",
                    "capabilities": ["projects", "read"],
                    "error_prefix": "acme2",
                    "source": "override",
                },
                {
                    "name": "alpha_1",
                    "version": 1,
                    "description": "",
                    "capabilities": [],
                    "error_prefix": "provider",
                    "source": "builtin",
                },
            ],
        )

    def test_register_rejects_invalid_names_plugins_and_versions(self):
        registry = ProviderRegistry()
        valid = ProviderPlugin(version=1, connect=_dummy_connect)
        for bad_name in ("", "Upper", "-leading-dash", "_leading_underscore", "has space", "a.b", "a" * 65):
            with self.subTest(bad_name=bad_name), self.assertRaises(ValueError):
                registry.register(bad_name, valid)
        with self.assertRaises(TypeError):
            registry.register("valid", "not-a-plugin")  # type: ignore[arg-type]
        for bad_version in (0, -1, True):
            with self.subTest(bad_version=bad_version), self.assertRaises(ValueError):
                registry.register("valid", ProviderPlugin(version=bad_version, connect=_dummy_connect))

    def test_board_metadata_preserves_destination_signature_backward_compatibility(self):
        fields = {"state": ProjectField("F1", "SINGLE_SELECT", {"Pendiente": "O1"})}
        plain = Board("B1", "https://example.test/b/1", fields, True)
        with_meta = Board("B1", "https://example.test/b/1", fields, True, metadata={"active_issue_count": 42})
        self.assertEqual(plain.metadata, {})
        self.assertEqual(
            destination_signature(("id",), plain),
            destination_signature(("id",), with_meta),
        )

    def test_entry_point_discovery_loads_valid_plugins_and_skips_broken_or_colliding(self):
        direct_plugin = ProviderPlugin(
            version=CONTRACT_VERSION,
            connect=_dummy_connect,
            name="jira-ext",
            description="External Jira plugin",
            capabilities=frozenset({"read", "write"}),
            error_prefix="jira",
        )
        factory_plugin = ProviderPlugin(
            version=CONTRACT_VERSION,
            connect=_dummy_connect,
            name="plane-ext",
            description="External Plane plugin",
            capabilities=frozenset({"read"}),
            error_prefix="plane",
        )
        collision_ep = _FakeEntryPoint("github-projects", lambda: direct_plugin)
        broken_load_ep = _FakeEntryPoint("broken-loader", lambda: (_ for _ in ()).throw(ImportError("missing dep")))
        bad_type_ep = _FakeEntryPoint("not-a-plugin", lambda: {"not": "plugin"})
        bad_name_ep = _FakeEntryPoint("INVALID-NAME", lambda: direct_plugin)

        def fake_entry_points(*, group: str):
            self.assertEqual(group, PROVIDER_ENTRY_POINT_GROUP)
            return [
                _FakeEntryPoint("jira-ext", lambda: direct_plugin),
                _FakeEntryPoint("plane-ext", lambda: (lambda: factory_plugin)),
                collision_ep,
                broken_load_ep,
                bad_type_ep,
                bad_name_ep,
            ]

        registry, warnings = default_registry(include_entry_points=True, entry_points_fn=fake_entry_points)
        self.assertEqual(registry.names(), ("github-projects", "jira-ext", "linear", "plane-ext"))
        self.assertIs(registry.get("jira-ext"), direct_plugin)
        self.assertIs(registry.get("plane-ext"), factory_plugin)
        self.assertFalse(collision_ep.loaded, "Colliding entry point must not be loaded or overwrite built-in")
        self.assertEqual(registry.get("github-projects").error_prefix, "github")
        self.assertEqual(registry.get("linear").error_prefix, "linear")

        by_ep = {item["entry_point"]: item["error"] for item in warnings}
        self.assertEqual(set(by_ep), {"github-projects", "broken-loader", "not-a-plugin", "INVALID-NAME"})
        self.assertIn("already registered", by_ep["github-projects"])
        self.assertIn("missing dep", by_ep["broken-loader"])
        self.assertIn("ProviderPlugin", by_ep["not-a-plugin"])

        descriptors = {entry["name"]: entry for entry in registry.describe()}
        self.assertEqual(descriptors["github-projects"]["source"], "builtin")
        self.assertEqual(descriptors["linear"]["source"], "builtin")
        self.assertEqual(descriptors["jira-ext"]["source"], "entry_point")
        self.assertEqual(descriptors["plane-ext"]["source"], "entry_point")
        self.assertTrue(set(descriptors["github-projects"]["capabilities"]).issubset(CANONICAL_CAPABILITIES))
        self.assertTrue(set(descriptors["linear"]["capabilities"]).issubset(CANONICAL_CAPABILITIES))

    def test_entry_points_fn_failure_is_captured_as_warning(self):
        def failing_ep(*, group: str):
            raise RuntimeError("metadata unreadable")

        registry, warnings = default_registry(include_entry_points=True, entry_points_fn=failing_ep)
        self.assertEqual(registry.names(), ("github-projects", "linear"))
        self.assertEqual(warnings, [{"entry_point": PROVIDER_ENTRY_POINT_GROUP, "error": "metadata unreadable"}])

    def test_registered_providers_remains_backward_compatible(self):
        providers = registered_providers()
        self.assertIn("github-projects", providers)
        self.assertIn("linear", providers)
        plugin = providers["github-projects"]
        self.assertIsInstance(plugin, ProviderPlugin)
        self.assertEqual(plugin.version, CONTRACT_VERSION)
        self.assertEqual(plugin.error_prefix, "github")
        linear = providers["linear"]
        self.assertIsInstance(linear, ProviderPlugin)
        self.assertEqual(linear.version, CONTRACT_VERSION)
        self.assertEqual(linear.error_prefix, "linear")
        self.assertTrue(callable(linear.validate_destination))

    def test_importing_task_policy_and_default_registry_does_not_eagerly_import_providers(self):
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
        result = subprocess.run(
            [sys.executable, "-I", "-c", script, str(REPO_ROOT)],
            check=True, capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(json.loads(result.stdout), {"github": False, "linear": False})


class PolicyAndSyncCustomProviderTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.personal = self.root / "personal"
        self.excluded = self.root / "excluded"
        self.personal.mkdir()
        self.excluded.mkdir()
        self.config_home = self.root / "config"
        self.settings = self.config_home / "pm-flow" / "tasks.toml"
        self.settings.parent.mkdir(parents=True)
        self.settings.write_text(
            'destination = "acme-personal"\n'
            f'personal_roots = [{json.dumps(str(self.personal))}]\n'
            f'excluded_roots = [{json.dumps(str(self.excluded))}]\n'
            'categories = ["research"]\n'
            'allowed_links = []\n'
            '[[destinations]]\n'
            'id = "acme-personal"\n'
            'profile = "personal"\n'
            'provider = "acme"\n'
            'version = 1\n'
            'account = "acme-org"\n'
            'target = "acme-team-1"\n'
            'board_url = "https://acme.example.test/boards/1"\n'
            '[destinations.options]\n'
            'workspace = "personal"\n'
            '[[destinations]]\n'
            'id = "acme-no-url"\n'
            'profile = "personal"\n'
            'provider = "acme"\n'
            'version = 1\n'
            'account = "acme-org"\n'
            'target = "acme-team-2"\n'
            '[destinations.options]\n'
            'workspace = "secondary"\n'
        )
        env = patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.config_home)})
        env.start()
        self.addCleanup(env.stop)
        self.store = TaskStore(self.root / "state" / "tasks.sqlite3", now=lambda: date(2026, 12, 14))

    def _acme_plugin(self, transport: _MockAcmeTransport, *, validate_fn=None) -> ProviderPlugin:
        state_names = {state: f"acme:{state}" for state in STATES}

        def connect(route: TrackingDestination, excluded_roots: tuple[Path, ...]) -> ProviderConnection:
            return ProviderConnection(
                transport=transport,
                capabilities=frozenset({"search", "read", "create", "update"}),
                state_names=state_names,
                incomplete="AcmeDrafting",
                confirmed="AcmeSynced",
                identity=(route.provider, route.account, route.target),
                draft_content_type="AcmeIssue",
            )

        return ProviderPlugin(
            version=CONTRACT_VERSION,
            connect=connect,
            name="acme",
            description="Mock Acme issue tracker",
            capabilities=frozenset({"read", "write", "draft"}),
            error_prefix="acme",
            validate_destination=validate_fn,
        )

    def test_policy_supports_non_github_default_destination_and_board_url_for(self):
        policy = TaskPolicy.load(self.settings)
        self.assertEqual(policy.destination, "acme-personal")
        self.assertIsNone(policy.board_url)
        self.assertIsNone(policy.github)
        route = policy.tracking_destination("acme-personal")
        self.assertEqual(route.provider, "acme")
        self.assertEqual(route.board_url, "https://acme.example.test/boards/1")
        self.assertEqual(policy.board_url_for("acme-personal"), "https://acme.example.test/boards/1")
        self.assertIsNone(policy.board_url_for("acme-no-url"))
        with self.assertRaises(TaskError) as missing:
            policy.board_url_for("does-not-exist")
        self.assertEqual(missing.exception.code, "queued_context_revoked")

        # Verify legacy default fallback still works when [github]/board_url is used
        legacy_cfg = self.root / "legacy.toml"
        legacy_cfg.write_text(
            'destination = "legacy-board"\n'
            'board_url = "https://github.com/users/example/projects/1"\n'
            f'personal_roots = [{json.dumps(str(self.personal))}]\n'
            f'excluded_roots = [{json.dumps(str(self.excluded))}]\n'
            'categories = ["research"]\n'
            '[[destinations]]\n'
            'id = "secondary-no-url"\n'
            'profile = "personal"\n'
            'provider = "acme"\n'
            'version = 1\n'
            'account = "acme-org"\n'
            'target = "acme-team-9"\n'
        )
        legacy_policy = TaskPolicy.load(legacy_cfg)
        self.assertEqual(
            legacy_policy.board_url_for("legacy-board"),
            "https://github.com/users/example/projects/1",
        )
        self.assertIsNone(legacy_policy.board_url_for("secondary-no-url"))

    def test_task_sync_end_to_end_with_custom_provider_plugin(self):
        transport = _MockAcmeTransport(metadata={"active_issue_count": 42, "free_tier_limit": 250})
        validated_routes: list[TrackingDestination] = []

        def validate_dest(route: TrackingDestination) -> None:
            validated_routes.append(route)
            if not (route.options or {}).get("workspace"):
                raise ValueError("Missing workspace option")

        plugin = self._acme_plugin(transport, validate_fn=validate_dest)
        engine = TaskSync(self.store, providers={"acme": plugin})

        # check() returns provider_metadata when Board.metadata is non-empty
        checked = engine.check()
        self.assertEqual(checked["provider"], "acme")
        self.assertEqual(checked["project_id"], "acme-team-1")
        self.assertEqual(checked["provider_metadata"], {"active_issue_count": 42, "free_tier_limit": 250})
        self.assertEqual(len(validated_routes), 1)

        # check() omits provider_metadata when Board.metadata is empty
        empty_transport = _MockAcmeTransport(metadata={})
        empty_engine = TaskSync(self.store, providers={"acme": self._acme_plugin(empty_transport)})
        empty_check = empty_engine.check()
        self.assertNotIn("provider_metadata", empty_check)

        # Full create + update + audit + uncertain-create recovery cycle with draft_content_type="AcmeIssue"
        policy = TaskPolicy.load()
        ctx = policy.context(self.personal, category="research")
        task = self.store.capture(
            **ctx.store_args(), origin=ctx.origin,
            project="research", title="Ship plugin architecture", next_step="Verify custom provider",
        )
        self.store.set_modes(destination="acme-personal", sync_mode="manual")

        transport.lose_create_once = True
        first = engine.sync("personal", "acme-personal")["operations"][-1]
        self.assertEqual(first["status"], "review")
        self.assertEqual(first["detail"], "mutation_uncertain")

        # Recovery reconciles the AcmeIssue draft and projects all fields
        recovered = engine.sync("personal", "acme-personal")["operations"][-1]
        self.assertEqual(recovered["status"], "synced")
        item = transport.get_item("acme-item-1")
        self.assertEqual(item.content_type, "AcmeIssue")
        self.assertEqual(item.values["task_key"], task["task_key"])
        self.assertEqual(item.values["state"], "acme:in_progress")
        self.assertEqual(item.values["publication"], "AcmeSynced")

        # Update cycle against existing AcmeIssue item
        self.store.update(
            task["id"], **ctx.store_args(), origin=ctx.origin,
            changes={"state": "in_review", "evidence": "All checks passed"},
        )
        updated = engine.sync("personal", "acme-personal")["operations"][-1]
        self.assertEqual(updated["status"], "synced")
        item = transport.get_item("acme-item-1")
        self.assertEqual(item.values["state"], "acme:in_review")
        self.assertEqual(item.values["evidence"], "All checks passed")

        # Audit confirms synced AcmeIssue item
        audit = engine.audit("personal", "acme-personal")
        self.assertEqual(audit["audited"][0]["status"], "verified")

        # External edit detected -> reconcile works with AcmeIssue
        transport.items["acme-item-1"] = replace(
            transport.items["acme-item-1"],
            values={**transport.items["acme-item-1"].values, "next_step": "External edit"},
        )
        drift = engine.audit("personal", "acme-personal")
        self.assertEqual(drift["audited"][0]["status"], "conflict")
        review = engine.reconcile(task["id"], "acme-personal")
        self.assertEqual(review["observed"]["next_step"], "External edit")
        ack = engine.reconcile(task["id"], "acme-personal", keep_local=review["review_token"])
        self.assertEqual(ack["status"], "pending")
        self.assertEqual(engine.sync("personal", "acme-personal")["operations"][-1]["status"], "synced")

    def test_custom_error_prefix_and_validate_destination_errors(self):
        transport = _MockAcmeTransport()

        def bad_validator(route: TrackingDestination) -> None:
            raise ValueError("Invalid workspace")

        # validate_destination ValueError -> ConfigurationError -> acme_configuration
        bad_engine = TaskSync(self.store, providers={"acme": self._acme_plugin(transport, validate_fn=bad_validator)})
        with self.assertRaises(TaskError) as err:
            bad_engine.check()
        self.assertEqual(err.exception.code, "acme_configuration")

        # validate_destination TypeError -> ConfigurationError -> acme_configuration
        def type_validator(route: TrackingDestination) -> None:
            raise TypeError("Bad option type")

        type_engine = TaskSync(self.store, providers={"acme": self._acme_plugin(transport, validate_fn=type_validator)})
        with self.assertRaises(TaskError) as err:
            type_engine.check()
        self.assertEqual(err.exception.code, "acme_configuration")

        # ReadError -> acme_read_unavailable
        transport.fail_verify = ReadError("network down")
        engine = TaskSync(self.store, providers={"acme": self._acme_plugin(transport)})
        with self.assertRaises(TaskError) as err:
            engine.check()
        self.assertEqual(err.exception.code, "acme_read_unavailable")

        # Write ReadError -> acme_write_unavailable
        transport.fail_verify = None
        transport.fail_write = ReadError("write timeout")
        policy = TaskPolicy.load()
        ctx = policy.context(self.personal, category="research")
        self.store.capture(
            **ctx.store_args(), origin=ctx.origin,
            project="research", title="Trigger write error", next_step="Check error code",
        )
        self.store.set_modes(destination="acme-personal", sync_mode="manual")
        op = engine.sync("personal", "acme-personal")["operations"][-1]
        self.assertEqual(op["detail"], "acme_write_unavailable")

    def test_cli_providers_and_open_on_non_github_destination(self):
        # pm task providers --json works even without tasks.toml or category
        clean_env = {
            key: value for key, value in os.environ.items()
            if not key.startswith(("PM_TASK_", "GIT_"))
        }
        clean_env.update(
            XDG_CONFIG_HOME=str(self.root / "missing-config"),
            PM_FLOW_DATA=str(self.root / "missing-state"),
        )
        res = subprocess.run(
            [str(PM), "task", "providers", "--json"],
            env=clean_env, cwd=self.root, capture_output=True, text=True, timeout=5, check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        payload = json.loads(res.stdout)
        self.assertTrue(payload["ok"])
        self.assertIsInstance(payload["warnings"], list)
        names = [entry["name"] for entry in payload["providers"]]
        self.assertIn("github-projects", names)
        self.assertIn("linear", names)
        gh = next(entry for entry in payload["providers"] if entry["name"] == "github-projects")
        self.assertEqual(gh["version"], CONTRACT_VERSION)
        self.assertEqual(gh["error_prefix"], "github")
        self.assertEqual(gh["source"], "builtin")
        self.assertIn("read", gh["capabilities"])
        self.assertIn("migrate_source", gh["capabilities"])
        lin = next(entry for entry in payload["providers"] if entry["name"] == "linear")
        self.assertEqual(lin["version"], CONTRACT_VERSION)
        self.assertEqual(lin["error_prefix"], "linear")
        self.assertEqual(lin["source"], "builtin")
        self.assertEqual(
            set(lin["capabilities"]),
            {"read", "write", "draft", "link_issue", "projects", "project_updates", "archive", "migrate_target"},
        )

        # Human output mode works too
        human = subprocess.run(
            [str(PM), "task", "providers"],
            env=clean_env, cwd=self.root, capture_output=True, text=True, timeout=5, check=False,
        )
        self.assertEqual(human.returncode, 0, human.stderr or human.stdout)
        self.assertIn("github-projects", human.stdout)
        self.assertIn("linear", human.stdout)

        # pm task open on a non-GitHub default destination returns its configured board_url
        configured_env = {
            **clean_env,
            "XDG_CONFIG_HOME": str(self.config_home),
            "PM_FLOW_DATA": str(self.root / "cli-state"),
        }
        started = subprocess.run(
            [str(PM), "task", "start", "--title", "Open test", "--next-step", "Verify URL",
             "--category", "research", "--json"],
            env=configured_env, cwd=self.personal, capture_output=True, text=True, timeout=5, check=True,
        )
        task_key = json.loads(started.stdout)["task"]["task_key"]
        opened = subprocess.run(
            [str(PM), "task", "open", task_key, "--category", "research", "--json"],
            env=configured_env, cwd=self.personal, capture_output=True, text=True, timeout=5, check=True,
        )
        open_payload = json.loads(opened.stdout)
        self.assertEqual(open_payload["url"], "https://acme.example.test/boards/1")
        self.assertEqual(open_payload["kind"], "board")


if __name__ == "__main__":
    unittest.main()
