import argparse
import json
import os
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

from pmflow import task_cli
from pmflow.coordination import apply
from pmflow.task_policy import TaskPolicy
from pmflow.task_store import Execution, TaskError, TaskStore

PM = Path(__file__).resolve().parents[1] / "bin" / "pm"


class RoutedPolicy:
    """The provider contract: each stored PM project routes to a configured destination and board."""

    def __init__(self, policy: TaskPolicy, routes: dict[str, str]) -> None:
        self._policy = policy
        self.routes = routes

    def __getattr__(self, name):
        return getattr(self._policy, name)

    @property
    def tracking_destinations(self):
        return {destination: self.tracking_destination(destination) for destination in self.routes.values()}

    def tracking_destination(self, destination):
        return SimpleNamespace(id=destination, board_url=f"https://github.com/users/example/projects/{destination}")

    def destination_for(self, project):
        return self.routes.get(project, self._policy.destination)

    def context(self, cwd, *, category=None, targets=(), project=None):
        context = self._policy.context(cwd, category=category, targets=targets)
        return context._replace(destination=self.destination_for(project or category))


class CoordinationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.personal = self.root / "personal"
        self.excluded = self.root / "excluded"
        self.repo = self.root / "repo"
        self.projects = self.root / "projects"
        for path in (self.personal, self.excluded, self.repo, self.projects / "alpha", self.projects / "beta"):
            path.mkdir(parents=True)
        for name in ("alpha", "beta"):
            (self.projects / name / ".pm-state.json").write_text("{}")
        for args in (("init", "-q"), ("remote", "add", "origin", "https://github.com/example/project")):
            subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True, check=True, timeout=5)
        self.config = self.root / "config" / "pm-flow" / "tasks.toml"
        self.config.parent.mkdir(parents=True)
        self.config.write_text(
            'destination = "fixture-board"\n'
            f'personal_roots = [{json.dumps(str(self.personal))}]\n'
            f'excluded_roots = [{json.dumps(str(self.excluded))}]\n'
            'categories = ["research", "docs"]\n'
            '[[repositories]]\n'
            f'root = {json.dumps(str(self.repo))}\n'
            'remote = "github.com/example/project"\n'
        )
        self.policy = TaskPolicy.load(self.config)
        self.store = TaskStore(self.root / "state" / "tasks.sqlite3")
        self.context = self.policy.context(self.personal, category="research")
        self.coordinator = Execution("claude", "coordinator", "coordinator")
        # Any program a network transport could start records itself here.
        fake_bin = self.root / "fake-bin"
        fake_bin.mkdir()
        self.network = self.root / "network-used"
        for name in ("gh", "curl", "wget"):
            script = fake_bin / name
            script.write_text(f"#!/bin/sh\necho {name} >> {self.network}\nexit 1\n")
            script.chmod(0o700)
        self.env = {key: value for key, value in os.environ.items() if not key.startswith(("PM_TASK_", "GIT_"))}
        self.env.update(
            PM_FLOW_DATA=str(self.root / "state"), XDG_CONFIG_HOME=str(self.config.parent.parent),
            PM_PROJECTS_ROOTS=str(self.projects), PATH=f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        )
        connect = patch("socket.socket.connect", side_effect=AssertionError("coordination used the network"))
        connect.start()
        self.addCleanup(connect.stop)
        self.sequence = 0

    def signal(self, kind, **fields):
        self.sequence += 1
        return {"v": 1, "id": f"signal-{self.sequence}", "kind": kind, **fields}

    def apply(self, signal, execution=None, *, policy=None, context=None):
        return apply(signal, store=self.store, policy=policy or self.policy, context=context or self.context,
                     execution=execution or self.coordinator)

    def cli(self, *args, expect=0, cwd=None, category="research"):
        options = ["--json", *(["--category", category] if category else [])]
        result = subprocess.run(
            [str(PM), "task", *args, *options], env=self.env, cwd=cwd or self.personal,
            capture_output=True, text=True, timeout=10, check=False,
        )
        self.assertEqual(result.returncode, expect, result.stderr or result.stdout)
        return json.loads(result.stdout)

    def run_routed(self, policy, *argv, sync=None):
        """Run one task command in this process, under a policy the subprocess CLI cannot load."""
        parser = argparse.ArgumentParser()
        task_cli.register(parser.add_subparsers())
        args = parser.parse_args(["task", *argv, "--category", "research"])
        with ExitStack() as stack:
            stack.enter_context(patch.object(TaskPolicy, "load", return_value=policy))
            stack.enter_context(patch.object(Path, "cwd", return_value=self.personal))
            stack.enter_context(patch.dict(os.environ, {
                "PM_FLOW_DATA": self.env["PM_FLOW_DATA"], "PM_PROJECTS_ROOTS": str(self.projects),
            }))
            if sync is not None:
                stack.enter_context(patch("pmflow.task_sync.TaskSync", sync))
            return task_cli._run(args)

    def coordinate(self, signal, *, client="claude", session="coordinator", execution=None, **options):
        identity = ["--client", client, "--session", session, *(["--execution", execution] if execution else [])]
        return self.cli("coordinate", json.dumps(signal), *identity, **options)

    def bound(self, session="coordinator", execution=None, client="claude"):
        identity = ["--client", client, "--session", session, *(["--execution", execution] if execution else [])]
        return self.cli("status", *identity)["task"]["task_key"]

    def count(self, table):
        with self.store.transaction() as db:
            return db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def test_coordinator_lifecycle_tracks_each_objective_without_user_or_network(self):
        first = self.coordinate(self.signal(
            "start", ref="goal-report", title="Entregar el informe", next_step="Reunir los datos",
        ))
        self.assertEqual((first["action"], first["task"]["task_key"], first["task"]["state"]),
                         ("captured", "PM-1", "in_progress"))
        for child in ("worker-1", "worker-2"):
            delegated = self.coordinate(self.signal("delegate", child=child, task="PM-1"))
            self.assertEqual((delegated["action"], delegated["task"]["task_key"]), ("delegated", "PM-1"))

        switched = self.coordinate(self.signal(
            "start", ref="goal-demo", title="Preparar la demo", next_step="Armar el guion",
        ))
        self.assertEqual((switched["action"], switched["previous"], switched["task"]["task_key"]),
                         ("switched", "PM-1", "PM-2"))
        late = self.coordinate(self.signal("progress", next_step="Comparar los resultados"), execution="worker-1")
        self.assertEqual((late["task"]["task_key"], late["task"]["next_step"]), ("PM-1", "Comparar los resultados"))
        earlier = self.coordinate(self.signal("progress", task="PM-1", next_step="Cerrar el informe"))
        self.assertEqual(earlier["task"]["task_key"], "PM-1")
        self.assertEqual(self.bound(), "PM-2")
        self.assertEqual(self.bound(execution="worker-2"), "PM-1")

        blocked = self.coordinate(self.signal(
            "block", blocker="Falta el acceso al entorno", unblock="Acceso concedido", next_step="Pedir el acceso",
        ))
        self.assertEqual(blocked["task"]["state"], "blocked")

        # A new client recovers the objective after the first one was interrupted.
        resumed = self.coordinate(self.signal("resume", ref="goal-demo"), client="codex", session="recovered")
        self.assertEqual((resumed["action"], resumed["task"]["task_key"]), ("resumed", "PM-2"))
        self.assertEqual((resumed["task"]["blocker"], resumed["task"]["unblock"], resumed["task"]["next_step"]),
                         ("Falta el acceso al entorno", "Acceso concedido", "Pedir el acceso"))
        self.assertEqual(resumed["pending_operations"], 2)
        self.assertEqual(resumed["reviews"], [])

        refused = self.coordinate({"v": 1, "id": "close-without-evidence", "kind": "close"},
                                  client="codex", session="recovered", expect=1)
        self.assertEqual(refused["error"]["code"], "invalid_signal")
        progress = self.coordinate(self.signal("progress", next_step="Validar la demo"), client="codex",
                                   session="recovered")
        self.assertEqual((progress["task"]["state"], progress["task"]["blocker"]), ("in_progress", None))
        closed = self.coordinate(self.signal("close", evidence="Demo validada con la lista de control"),
                                 client="codex", session="recovered")
        self.assertEqual((closed["task"]["state"], closed["task"]["next_step"]), ("done", ""))

        tasks = self.cli("list")["tasks"]
        self.assertEqual([(task["task_key"], task["state"]) for task in tasks], [("PM-1", "in_progress"), ("PM-2", "done")])
        self.assertEqual({operation["status"] for operation in self.cli("queue")["operations"]},
                         {"pending", "superseded"})
        self.assertFalse(self.network.exists())

    def test_same_reference_from_concurrent_coordinators_shares_one_task(self):
        self.store.modes()
        barrier = Barrier(2)

        def start(session):
            barrier.wait()
            return self.apply(self.signal("start", ref="shared-goal", title="Migrar la base", next_step="Medir"),
                              Execution("claude", session, session))

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [future.result() for future in [pool.submit(start, name) for name in ("first", "second")]]
        self.assertEqual({result["task"]["id"] for result in results}, {results[0]["task"]["id"]})
        self.assertEqual(sorted(result["action"] for result in results), ["captured", "reused"])
        self.assertEqual([item["revision"] for item in self.store.queue("personal", "fixture-board")], [1])
        for session in ("first", "second"):
            self.assertEqual(self.store.binding(Execution("claude", session, session), **self.context.store_args())
                             ["task_key"], "PM-1")

    def test_replayed_signal_is_idempotent_and_reused_ids_are_refused(self):
        start = self.signal("start", ref="goal", title="Revisar el flujo", next_step="Leer el código")
        first = self.apply(start)
        self.assertEqual(self.apply(start), {"action": "captured", "task": first["task"], "replayed": True})
        progress = self.signal("progress", next_step="Probar el flujo")
        self.assertEqual(self.apply(progress)["task"]["revision"], 2)
        replay = self.apply(progress)
        self.assertEqual((replay["replayed"], replay["task"]["revision"]), (True, 2))
        self.assertEqual(self.count("task_outbox"), 2)
        with self.assertRaises(TaskError) as conflict:
            self.apply({**progress, "next_step": "Otro paso"})
        self.assertEqual(conflict.exception.code, "signal_conflict")
        with self.assertRaises(TaskError) as other:
            self.apply(progress, Execution("codex", "other", "other"))
        self.assertEqual(other.exception.code, "signal_conflict")

    def test_replay_checks_scope_and_route_before_returning_the_task(self):
        policy = RoutedPolicy(self.policy, {"alpha": "alpha-board"})
        context = policy.context(self.repo)
        start = self.signal("start", ref="goal", title="Alfa", next_step="Medir", project="alpha")
        self.enterContext(patch.dict(os.environ, {"PM_PROJECTS_ROOTS": str(self.projects)}))
        first = self.apply(start, policy=policy, context=context)
        self.assertEqual(self.apply(start, policy=policy, context=context)["task"], first["task"])
        with self.assertRaises(TaskError) as elsewhere:
            self.apply(start, policy=policy, context=policy.context(self.personal, category="research"))
        self.assertEqual((elsewhere.exception.code, elsewhere.exception.details), ("signal_conflict", None))
        policy.routes["alpha"] = "moved-board"
        with self.assertRaises(TaskError) as moved:
            self.apply(start, policy=policy, context=context)
        self.assertEqual((moved.exception.code, moved.exception.details), ("route_changed", None))

    def test_stale_worker_events_cannot_overwrite_a_newer_change(self):
        self.apply(self.signal("start", ref="goal", title="Depurar la carga", next_step="Reproducir"))
        worker = Execution("claude", "coordinator", "worker")
        self.assertEqual(self.apply(self.signal("delegate", child="worker"))["task"]["revision"], 1)
        self.assertEqual(self.apply(self.signal("progress", next_step="Medir"), worker)["task"]["revision"], 2)
        self.apply(self.signal("progress", next_step="Revisar la medición"))

        def stale(signal, execution=worker, code="stale_signal"):
            with self.assertRaises(TaskError) as error:
                self.apply(signal, execution)
            self.assertEqual(error.exception.code, code)

        # The coordinator's newer step has the same state, and the worker's older one cannot replace it.
        stale(self.signal("progress", next_step="Seguir con la carga"))
        self.apply(self.signal("delegate", child="worker"))
        stale(self.signal("progress", next_step="Seguir con la carga"))
        self.apply(self.signal("block", blocker="Falta la base", unblock="Base disponible"))
        stale(self.signal("progress", next_step="Seguir con la carga"))
        task = self.store.get("personal", "fixture-board", "PM-1")
        self.assertEqual((task["revision"], task["state"], task["next_step"]), (4, "blocked", "Revisar la medición"))

        fresh = Execution("claude", "coordinator", "fresh")
        self.apply(self.signal("delegate", child="fresh"))
        self.assertEqual(self.apply(self.signal("progress", next_step="Medir otra vez"), fresh)["task"]["state"],
                         "in_progress")
        closed = self.apply(self.signal("close", evidence="Carga verificada"))
        self.assertEqual((closed["task"]["state"], closed["task"]["revision"]), ("done", 6))
        again = self.apply(self.signal("close", evidence="Carga verificada"))
        self.assertEqual((again["action"], again["task"]["revision"]), ("unchanged", 6))
        for execution in (self.coordinator, worker, fresh):
            stale(self.signal("close", evidence="Otra evidencia"), execution, "invalid_transition")
        self.assertEqual(self.store.get("personal", "fixture-board", "PM-1")["evidence"], "Carga verificada")

    def test_a_natively_launched_worker_cannot_update_after_the_parent_blocks(self):
        self.coordinate(self.signal("start", ref="goal", title="Depurar la carga", next_step="Reproducir"))
        worker = Execution("claude", "coordinator", "native")
        self.store.inherit(worker, self.coordinator, **self.context.store_args())
        identity = ("--client", "claude", "--session", "coordinator")
        self.cli("update", "PM-1", "--state", "blocked", "--blocker", "Falta la base", "--unblock",
                 "Base disponible", *identity)
        # A duplicate launch event after the block does not refresh what the worker saw.
        self.store.inherit(worker, self.coordinator, **self.context.store_args())
        late = self.cli("update", "PM-1", "--next-step", "Seguir con la carga", "--progress", *identity,
                        "--execution", "native", expect=1)
        self.assertEqual(late["error"]["code"], "stale_signal")
        task = self.cli("status", "PM-1")["task"]
        self.assertEqual((task["revision"], task["state"], task["next_step"]), (2, "blocked", "Reproducir"))

        launched = Execution("claude", "coordinator", "launched")
        self.store.inherit(launched, self.coordinator, **self.context.store_args())
        for next_step, revision in (("Pedir la base", 3), ("Cargar la base", 4)):
            own = self.cli("update", "PM-1", "--next-step", next_step, *identity, "--execution", "launched")
            self.assertEqual(own["task"]["revision"], revision)
        self.cli("update", "PM-1", "--next-step", "Verificar la carga", *identity)
        stale = self.cli("update", "PM-1", "--next-step", "Repetir", *identity, "--execution", "launched", expect=1)
        self.assertEqual(stale["error"]["code"], "stale_signal")

    def test_interrupted_signal_leaves_no_partial_state(self):
        start = self.signal("start", ref="goal", title="Preparar la entrega", next_step="Revisar el plan")
        with patch.object(TaskStore, "_bind", side_effect=RuntimeError("interrupted")), self.assertRaises(RuntimeError):
            self.apply(start)
        for table in ("tasks", "task_outbox", "task_bindings", "task_references", "task_signals"):
            self.assertEqual(self.count(table), 0, table)
        retried = self.apply(start)
        self.assertEqual((retried["action"], retried["task"]["task_key"]), ("captured", "PM-1"))

    def test_ambiguous_objective_stays_in_local_review_until_the_coordinator_selects(self):
        self.apply(self.signal("start", ref="goal-a", title="Revisar el contrato", next_step="Leerlo"))
        other = Execution("codex", "other", "other")
        review = self.apply(self.signal("start", ref="goal-b", title="REVISAR el contrato", next_step="Leerlo"), other)
        self.assertEqual(review, {"action": "review", "task": None, "candidates": ["PM-1"]})
        self.assertEqual(self.count("tasks"), 1)
        resumed = self.apply(self.signal("resume", ref="goal-a"), other)
        self.assertEqual(resumed["reviews"], [{"objective": "goal-b", "candidates": ["PM-1"]}])

        selected = self.apply(self.signal("start", ref="goal-b", task="PM-1"), other)
        self.assertEqual((selected["action"], selected["task"]["task_key"]), ("reused", "PM-1"))
        self.assertEqual(self.apply(self.signal("resume", ref="goal-b"), other)["reviews"], [])
        distinct = self.apply(self.signal(
            "start", ref="goal-c", title="Revisar el contrato", next_step="Comparar versiones",
            distinct_from=["PM-1"], distinct_reason="Otra versión del contrato",
        ), other)
        self.assertEqual((distinct["action"], distinct["task"]["task_key"]), ("switched", "PM-2"))
        with self.assertRaises(TaskError) as conflict:
            self.apply(self.signal("start", ref="goal-c", task="PM-1"), other)
        self.assertEqual(conflict.exception.code, "objective_conflict")

    def test_objective_stays_in_its_scope(self):
        self.coordinate(self.signal("start", ref="goal-scope", title="Ordenar notas", next_step="Leerlas"))
        for options in ({"cwd": self.repo, "category": None}, {"category": "docs"}):
            for signal in (self.signal("resume", ref="goal-scope"),
                           self.signal("start", ref="goal-scope", title="Ordenar notas", next_step="Leerlas")):
                with self.subTest(options=options, kind=signal["kind"]):
                    refused = self.coordinate(signal, session="elsewhere", expect=1, **options)
                    self.assertEqual(refused["error"]["code"], "scope_mismatch")
        outside = self.coordinate(self.signal("start", ref="goal-out", title="Otra", next_step="Ver"),
                                  cwd=self.excluded, expect=1)
        self.assertEqual(outside["error"]["code"], "excluded_context")
        self.assertEqual(len(self.cli("list")["tasks"]), 1)

    def test_children_stay_on_the_objective_they_received(self):
        self.apply(self.signal("start", ref="goal-a", title="Analizar la caída", next_step="Leer logs"))
        child = Execution("claude", "coordinator", "child")
        self.apply(self.signal("delegate", child="child"))
        self.apply(self.signal("start", ref="goal-b", title="Escribir el reporte", next_step="Bosquejar"))
        for signal in (self.signal("progress", task="PM-2", next_step="Otro"),
                       self.signal("start", ref="goal-c", title="Nueva", next_step="Ver"),
                       self.signal("resume", ref="goal-b")):
            with self.subTest(kind=signal["kind"]), self.assertRaises(TaskError) as frozen:
                self.apply(signal, child)
            self.assertEqual(frozen.exception.code, "frozen_binding")
        self.assertEqual(self.count("tasks"), 2)
        self.assertEqual(self.apply(self.signal("progress", next_step="Medir"), child)["task"]["task_key"], "PM-1")
        nested = self.apply(self.signal("delegate", child="grandchild"), child)
        self.assertEqual(nested["task"]["task_key"], "PM-1")
        with self.assertRaises(TaskError) as stale:
            self.apply(self.signal("delegate", child="late", task="PM-1"))
        self.assertEqual(stale.exception.code, "stale_binding")

    def test_signals_are_structured_and_checked_before_any_write(self):
        cases = {
            "invalid_signal": [
                [], {"id": "a", "kind": "start", "title": "T", "next_step": "N"},
                {"v": True, "id": "a", "kind": "resume", "ref": "goal"},
                {"v": 2, "id": "a", "kind": "resume", "ref": "goal"},
                {"v": 1, "id": "a", "kind": ["start"]}, {"v": 1, "id": "a", "kind": "finish"},
                {"v": 1, "id": "bad id", "kind": "resume", "ref": "goal"},
                {"v": 1, "id": "a", "kind": "resume", "ref": "goal", "title": "T"},
                {"v": 1, "id": "a", "kind": "resume", "ref": "goal", "extra": 1},
                {"v": 1, "id": "a", "kind": "close"}, {"v": 1, "id": "a", "kind": "block", "blocker": "B"},
                {"v": 1, "id": "a", "kind": "start", "next_step": "N"},
                {"v": 1, "id": "a", "kind": "progress", "next_step": 5},
                {"v": 1, "id": "a", "kind": "progress", "next_step": "N", "task": "PM 1"},
                {"v": 1, "id": "a", "kind": "start", "ref": "goal", "distinct_from": "PM-1"},
                {"v": 1, "id": "a", "kind": "start", "ref": "goal", "project": ""},
                {"v": 1, "id": "a", "kind": "resume", "ref": "bad ref"},
            ],
            "unsafe_content": [{"v": 1, "id": "a", "kind": "start", "title": "T", "next_step": "Copiar /home/x"}],
            "unsafe_link": [{"v": 1, "id": "a", "kind": "resume", "ref": "https://github.com/other/repo/issues/1"}],
        }
        for code, signals in cases.items():
            for signal in signals:
                with self.subTest(signal=signal), self.assertRaises(TaskError) as error:
                    self.apply(signal)
                self.assertEqual(error.exception.code, code)
        with self.assertRaises(TaskError) as anonymous:
            apply(self.signal("resume", ref="goal"), store=self.store, policy=self.policy, context=self.context,
                  execution=None)
        self.assertEqual(anonymous.exception.code, "invalid_execution")
        for code, signal in (("missing_binding", self.signal("progress", next_step="N")),
                             ("task_not_found", self.signal("resume", ref="unknown"))):
            with self.assertRaises(TaskError) as error:
                self.apply(signal)
            self.assertEqual(error.exception.code, code)
        self.assertEqual(self.count("tasks"), 0)
        malformed = self.cli("coordinate", "not json", "--client", "claude", "--session", "coordinator", expect=1)
        self.assertEqual(malformed["error"]["code"], "invalid_signal")
        self.assertEqual(self.cli("coordinate", "{}", expect=1)["error"]["code"], "invalid_execution")

    def test_close_help_and_validation_show_the_expected_signal_without_echoing_input(self):
        help_text = subprocess.run(
            [str(PM), "task", "coordinate", "--help"], env=self.env, cwd=self.personal,
            capture_output=True, text=True, timeout=10, check=True,
        ).stdout
        example = json.loads(next(line.strip() for line in help_text.splitlines() if line.strip().startswith("{")))
        self.assertEqual(example["kind"], "close")
        self.coordinate(self.signal("start", title="Verify receipt", next_step="Read it back"))
        for fields in ({"evidence": ["private-value"]}, {"result": "private-value"}):
            error = self.coordinate(self.signal("close", **fields), expect=1)["error"]
            self.assertEqual(error["code"], "invalid_signal")
            self.assertIn("evidence", error["message"])
            self.assertIn("string", error["message"])
            self.assertNotIn("private-value", json.dumps(error))
        self.assertEqual(self.coordinate(example)["task"]["state"], "done")

    def test_project_filter_limits_discovery_even_when_projects_share_a_board(self):
        for name in ("alpha", "beta"):
            self.coordinate(self.signal("start", project=name, title=f"Receipt for {name}", next_step="Read"))
        for args in (("list", "--view", "open"), ("find", "receipt")):
            self.assertEqual([t["task_key"] for t in self.cli(*args)["tasks"]], ["PM-1", "PM-2"])
            explicit = self.cli(*args, "--project", "beta")
            self.assertEqual([t["task_key"] for t in explicit["tasks"]], ["PM-2"])
            for empty in ("", "  "):
                rejected = self.cli(*args, "--project", empty, expect=1)
                self.assertEqual(rejected["error"]["code"], "project_required")
                self.assertNotIn("tasks", rejected)

    def test_tasks_keep_the_destination_their_project_routes_to(self):
        policy = RoutedPolicy(self.policy, {"alpha": "alpha-board", "beta": "beta-board"})
        context = policy.context(self.repo)
        self.assertEqual(context.destination, "fixture-board")
        other = Execution("codex", "other", "other")
        with patch.dict(os.environ, {"PM_PROJECTS_ROOTS": str(self.projects)}):
            alpha = self.apply(self.signal("start", ref="goal-alpha", title="Alfa", next_step="Medir", project="alpha"),
                               policy=policy, context=context)
            beta = self.apply(self.signal("start", ref="goal-beta", title="Beta", next_step="Medir", project="beta"),
                              other, policy=policy, context=context)
        self.assertEqual((alpha["task"]["destination"], beta["task"]["destination"]), ("alpha-board", "beta-board"))
        updated = self.apply(self.signal("progress", task="PM-1", next_step="Comparar"), policy=policy, context=context)
        self.assertEqual((updated["task"]["destination"], updated["task"]["revision"]), ("alpha-board", 2))
        child = self.apply(self.signal("delegate", child="child"), policy=policy, context=context)
        self.assertEqual(child["task"]["destination"], "alpha-board")
        resumed = self.apply(self.signal("resume", ref="goal-beta"), policy=policy, context=context)
        self.assertEqual((resumed["action"], resumed["task"]["destination"]), ("switched", "beta-board"))
        with self.store.transaction() as db:
            self.assertEqual([row[0] for row in db.execute("SELECT destination FROM task_outbox ORDER BY rowid")],
                             ["alpha-board", "beta-board", "alpha-board"])
        self.assertEqual(task_cli._existing(self.store, policy, context, reference="PM-2").destination, "beta-board")
        single = self.apply(self.signal("start", ref="goal-single", title="Única", next_step="Medir"),
                            Execution("codex", "single", "single"))["task"]
        self.assertEqual(single["destination"], "fixture-board")
        kept = task_cli._existing(self.store, self.policy, self.context, reference=single["task_key"])
        self.assertEqual((kept.destination, kept.scope), ("fixture-board", self.context.scope))

        policy.routes["alpha"] = "moved-board"
        for check in (lambda: self.apply(self.signal("progress", task="PM-1", next_step="Ver"), policy=policy,
                                         context=context),
                      lambda: task_cli._existing(self.store, policy, context, reference="PM-1")):
            with self.assertRaises(TaskError) as moved:
                check()
            self.assertEqual(moved.exception.code, "route_changed")

    def test_a_stable_reference_names_one_task_per_destination(self):
        policy = RoutedPolicy(self.policy, {"alpha": "alpha-board", "beta": "beta-board"})
        context = policy.context(self.repo)
        other = Execution("codex", "other", "other")

        def apply(kind, execution=None, **fields):
            return self.apply(self.signal(kind, ref="release", **fields), execution, policy=policy, context=context)

        release = {"title": "Publicar la versión", "next_step": "Etiquetar"}
        with patch.dict(os.environ, {"PM_PROJECTS_ROOTS": str(self.projects)}):
            alpha = apply("start", project="alpha", **release)
            beta = apply("start", project="beta", **release)
            self.assertEqual((alpha["action"], alpha["task"]["task_key"], alpha["task"]["destination"]),
                             ("captured", "PM-1", "alpha-board"))
            self.assertEqual((beta["action"], beta["previous"], beta["task"]["task_key"], beta["task"]["destination"]),
                             ("switched", "PM-1", "PM-2", "beta-board"))
            self.assertEqual(apply("start", other, project="alpha", **release)["task"]["task_key"], "PM-1")
            for kind, fields in (("resume", {}), ("start", release)):
                with self.subTest(kind=kind), self.assertRaises(TaskError) as ambiguous:
                    apply(kind, other, **fields)
                self.assertEqual((ambiguous.exception.code, ambiguous.exception.details),
                                 ("ambiguous_reference", ["PM-1", "PM-2"]))
            resumed = apply("resume", other, project="beta")
            self.assertEqual((resumed["action"], resumed["task"]["task_key"]), ("switched", "PM-2"))
        self.assertEqual(self.count("tasks"), 2)

    def test_cli_follows_the_route_of_each_project(self):
        policy = RoutedPolicy(self.policy, {"alpha": "alpha-board", "beta": "beta-board"})
        context = policy.context(self.personal, category="research")
        with patch.dict(os.environ, {"PM_PROJECTS_ROOTS": str(self.projects)}):
            for name, execution in (("alpha", None), ("beta", Execution("codex", "other", "other"))):
                self.apply(self.signal("start", title=f"Publicar {name}", next_step="Etiquetar", project=name),
                           execution, policy=policy, context=context)
        opened = self.run_routed(policy, "open", "PM-2")
        self.assertEqual((opened["url"], opened["kind"]), ("https://github.com/users/example/projects/beta-board", "board"))
        for name, key in (("alpha", "PM-1"), ("beta", "PM-2")):
            for args in (("list",), ("find", "Publicar")):
                found = self.run_routed(policy, *args, "--project", name)["tasks"]
                self.assertEqual([task["task_key"] for task in found], [key])
        listed = self.run_routed(policy, "list")["tasks"]
        self.assertEqual([(task["task_key"], task["destination"]) for task in listed],
                         [("PM-1", "alpha-board"), ("PM-2", "beta-board")])
        found = self.run_routed(policy, "find", "Publicar")["tasks"]
        self.assertEqual([task["task_key"] for task in found], ["PM-1", "PM-2"])

        class Sync:
            def __init__(self, store):
                pass

            def queue(self, profile, destination):
                return [{"destination": destination}]

        self.run_routed(policy, "mode", "--sync-mode", "manual")
        self.assertEqual(self.store.modes("fixture-board")["sync_mode"], "manual")
        queued = self.run_routed(policy, "queue", sync=Sync)
        self.assertEqual(queued, {"sync_mode": "manual", "operations": [
            {"destination": "fixture-board"}, {"destination": "alpha-board"}, {"destination": "beta-board"},
        ]})
        self.assertEqual(self.run_routed(self.policy, "queue", sync=Sync)["operations"],
                         [{"destination": "fixture-board"}])

    def test_cli_drains_every_configured_destination(self):
        class Sync:
            def __init__(self, store):
                pass

            def sync(self, profile, destination=None, *, automatic=False):
                return {"profile": profile, "destination": destination, "automatic": automatic}

        for automatic in (False, True):
            argv = ["sync", *(["--automatic"] if automatic else [])]
            self.assertEqual(self.run_routed(self.policy, *argv, sync=Sync),
                             {"profile": "personal", "destination": None, "automatic": automatic})
