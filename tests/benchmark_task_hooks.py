"""Time three concurrent native edit hooks with isolated tasks and no network.

python3 tests/benchmark_task_hooks.py --rounds 20 --budget-ms 150
python3 tests/benchmark_task_hooks.py --entry hooks/task-tracking.py
"""

import argparse
import json
import math
import os
import resource
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pmflow.task_policy import TaskPolicy
from pmflow.task_store import Execution, TaskStore

EDITS = {
    "claude": ("Write", {"file_path": "safe.txt", "content": "ok"}),
    "codex": ("apply_patch", {"command": "*** Begin Patch\n*** Add File: safe.txt\n+ok\n*** End Patch"}),
    "opencode": ("write", {"path": "safe.txt", "content": "ok"}),
}


def prepare(repo):
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", "https://github.com/example/project"], check=True)
    config = repo.parent / "config/pm-flow/tasks.toml"
    config.parent.mkdir(parents=True, mode=0o700)
    config.write_text(
        'destination = "fixture-board"\n[[repositories]]\n'
        f'root = {json.dumps(str(repo))}\nremote = "github.com/example/project"\n'
    )
    config.chmod(0o600)
    context = TaskPolicy.load().context(repo)
    store = TaskStore()
    store.set_modes(destination=context.destination, hook_mode="enforce", sync_mode="paused")
    keys = {}
    for client in EDITS:
        session = f"{client}-bound"
        task = store.capture(
            **context.store_args(), origin=context.origin, project="fixture", title=f"Verify {client} edit",
            next_step="Check native edit", execution=Execution(client, session, session),
        )
        keys[client] = task["task_key"]
    return keys


def invoke(command, repo, client, key, barrier):
    session = f"{client}-bound" if key else f"{client}-unbound"
    tool, inputs = EDITS[client]
    payload = json.dumps({"hook_event_name": "PreToolUse", "session_id": session,
                          "cwd": str(repo), "tool_name": tool, "tool_input": inputs})
    heartbeat = repo.parent / "data" / f"task-hook-{client}.json"
    heartbeat.unlink(missing_ok=True)
    barrier.wait(timeout=10)
    started = time.perf_counter_ns()
    result = subprocess.run(
        [*command, "--client", client, "--enforce"], cwd=repo, input=payload,
        text=True, capture_output=True, check=True, timeout=10,
    )
    elapsed = (time.perf_counter_ns() - started) / 1e6
    decision = "allow" if key else "blocked"
    reason = ("No durable PM task is linked. Run pm-scaffold.py task start or resume before editing. "
              f"Use --client {client} --session {session}.")
    expected = {} if key else {"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason,
    }}
    if client == "opencode":
        expected = {"decision": decision, "route": "native_edit"}
        expected.update({"task_key": key} if key else {"reason": reason, "visible": True})
    if not result.stdout.strip() or json.loads(result.stdout) != expected or result.stderr:
        raise RuntimeError(f"{client} expected {expected}, got {result.stdout} {result.stderr}")
    # An empty native reply could also mean the gate never ran.
    beat = json.loads(heartbeat.read_text())
    if (beat["decision"], beat["route"], beat["enabled"]) != (decision, "native_edit", True):
        raise RuntimeError(f"{client} unexpected heartbeat: {beat}")
    return elapsed, started


def cpu_usage():
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return usage.ru_utime + usage.ru_stime


def cgroup_counters():
    """Report sibling CPU and parent throttling where cgroup v2 exposes both."""
    try:
        group = Path("/sys/fs/cgroup") / Path("/proc/self/cgroup").read_text().split("0::/")[1].splitlines()[0]

        def stats(path):
            return dict(line.split() for line in (path / "cpu.stat").read_text().splitlines())

        parent = stats(group.parent)
        return int(parent["usage_usec"]) - int(stats(group)["usage_usec"]), int(parent["nr_throttled"])
    except (IndexError, KeyError, OSError, ValueError):
        return None


def measure(pool, command, repo, keys, rounds):
    samples = {client: [] for client in EDITS}
    worst_skew = 0
    before = cgroup_counters()
    cpu = cpu_usage()
    start = time.perf_counter()
    for _ in range(rounds):
        barrier = threading.Barrier(len(EDITS))
        jobs = {c: pool.submit(invoke, command, repo, c, keys.get(c), barrier) for c in EDITS}
        starts = []
        for client, job in jobs.items():
            elapsed, started = job.result()
            samples[client].append(elapsed)
            starts.append(started)
        worst_skew = max(worst_skew, max(starts) - min(starts))
    wall = time.perf_counter() - start
    after = cgroup_counters()
    times = [t for group in samples.values() for t in group]

    def p95(values):
        return sorted(values)[math.ceil(0.95 * len(values)) - 1]

    report = {
        "scenario": "bound" if keys else "unbound", "verified": len(times),
        "p50_ms": statistics.median(times), "p95_ms": p95(times), "max_ms": max(times),
        "client_p95_ms": {c: p95(group) for c, group in samples.items()},
        "mean_cpu_ms": (cpu_usage() - cpu) * 1000 / len(times), "max_start_skew_ms": worst_skew / 1e6,
        "load_average": os.getloadavg(),
    }
    if before and after:
        report.update(other_cpu_cores=(after[0] - before[0]) / 1e6 / wall, throttled_periods=after[1] - before[1])
    print(json.dumps(report), flush=True)
    return report["p95_ms"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--entry", choices=["bin/pm-hook", "hooks/task-tracking.py"], default="bin/pm-hook")
    parser.add_argument("--rounds", type=int, default=20, help="Three edits per round, repeated for both scenarios")
    parser.add_argument("--python", default=sys.executable, help="Interpreter for each hook process")
    parser.add_argument("--budget-ms", type=float, help="Fail if either scenario's p95 exceeds this limit")
    args = parser.parse_args()
    python = shutil.which(args.python)
    if not python or args.rounds < 1 or (args.budget_ms is not None and not 0 < args.budget_ms < math.inf):
        parser.error("Specify an available interpreter and positive rounds and budget")
    flags = "-IS" if args.entry == "bin/pm-hook" else "-I"
    command = [str(Path(python).absolute()), flags, str(ROOT / args.entry)]
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
        "HOME": tmp, "PM_FLOW_DATA": f"{tmp}/data", "XDG_CONFIG_HOME": f"{tmp}/config",
        "PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
    }, clear=True):
        version = subprocess.check_output([*command[:2], "-V"], text=True).strip()
        print(json.dumps({"driver": sys.version.split()[0], "hook": version, "command": command,
                          "rounds_per_scenario": args.rounds}), flush=True)
        repo = Path(tmp).resolve() / "repo"
        keys = prepare(repo)
        with ThreadPoolExecutor(max_workers=len(EDITS)) as pool:
            results = [measure(pool, command, repo, bindings, args.rounds) for bindings in ({}, keys)]
    if args.budget_ms is not None and max(results) > args.budget_ms:
        sys.exit(f"Worst scenario p95 {max(results):.3f} ms exceeds the {args.budget_ms:g} ms budget")


if __name__ == "__main__":
    main()
