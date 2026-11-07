"""The journal worker: turns an ended session's transcript into a day entry in the project's
implementation log, items in the day ledger and, when enabled, Basic Memory notes.

A job is a file in data_dir()/queue. `run` drains the queue under one flock; every side
effect of a job is idempotent and recorded in a per-job step ledger, so a crash or a retry
never applies anything twice and never calls the model a second time.
"""

import fcntl
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path

from pmflow import errors, gate, journal_prompt, lifecycle, sessions, state, transcript
from pmflow.paths import data_dir, project_key, projects_roots

MAX_ATTEMPTS = 2
MAX_CHUNKS = 5  # model calls per job; the oldest chunks of a longer session are omitted
SEEN_KEEP = 50_000
CHILD_TIMEOUT = 300
BM_TIMEOUT = 30
DEFAULT_DAILY_USD = 5.0
NO_LOG = {"focus": "", "decisions": [], "discoveries": [], "action_items": [], "notes": []}
OMITTED_NOTE = "Early work in this session was omitted: it was too long to journal in full"
SECTIONS = ("Focus", "Decisions", "Discoveries", "Action items", "Notes")
DEFAULT_BM_PROJECTS = "personal=main,work=main"

MAX_BULLETS, MAX_ITEMS, MAX_QUOTES = 12, 30, 5
MAX_BULLET_CHARS, MAX_TEXT_CHARS, MAX_QUOTE_CHARS = 400, 500, 400

# The child gets what claude needs to authenticate and nothing else: the worker's own
# environment carries tokens for unrelated systems.
CHILD_ENV_KEYS = {"HOME", "PATH", "USER", "LOGNAME", "LANG", "DBUS_SESSION_BUS_ADDRESS", "CLAUDE_CONFIG_DIR"}
CHILD_ENV_PREFIXES = ("LC_", "XDG_")


class JournalError(Exception):
    pass


class _Capped(Exception):
    """The daily model budget is spent: leave the job queued."""


# ─── Queue ────────────────────────────────────────────────────────────────────

def _dir(*parts: str) -> Path:
    path = data_dir().joinpath(*parts)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _queue() -> Path:
    return data_dir() / "queue"  # read paths use this and never create the directory


def _queued() -> list[Path]:
    return sorted(p for p in _queue().glob("*.json") if not p.name.endswith(".steps.json"))


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")  # local calendar day (I10)


def enqueue(session_id: str, transcript_path: str | None, bound: str | None = None,
            candidate: str | None = None, day: str | None = None) -> Path:
    """Queue a job. A queued or failed job for the same session is updated in place (a failed one
    stays failed, waiting for `pm journal retry`), so its step ledger and the model result in it
    stay attached instead of being orphaned and the model is not called twice."""
    day = day or _today()
    for old in _queued() + _failed_files():
        job = state.read_dict(old)
        if job and job.get("session_id") == session_id:
            job.update(transcript_path=transcript_path, bound=bound or job.get("bound"),
                       candidate=candidate or job.get("candidate"), day=day)
            state.write_json(old, job)
            return old
    safe = re.sub(r"[^\w.-]", "_", session_id)
    path = _dir("queue") / f"{time.time_ns()}-{safe}.json"
    state.write_json(path, {
        "session_id": session_id, "transcript_path": transcript_path, "bound": bound,
        "candidate": candidate, "day": day, "attempts": 0,
    })
    return path


def enqueue_claim(claim: dict, ended_at: float | None = None) -> bool:
    """The one queue rule: a Claude session that has a transcript and touched a project (bound
    or candidate) gets a job, dated by the local day it ended. The worker decides whether it is
    worth a model call. `ended_at` is epoch seconds; default the claim's `ended_at`, else now."""
    if not claim.get("session_id") or not claim.get("transcript_path") \
            or not (claim.get("bound") or claim.get("candidate")):
        return False
    if ended_at is None:
        parsed = lifecycle.parse_iso(claim.get("ended_at"))
        ended_at = parsed.timestamp() if parsed else time.time()
    enqueue(claim["session_id"], claim["transcript_path"], claim.get("bound"), claim.get("candidate"),
            datetime.fromtimestamp(ended_at).strftime("%Y-%m-%d"))
    return True


def spawn_worker() -> None:
    """Start `pm journal run` detached, so it outlives a hook that is cancelled after ~1.5 s."""
    try:
        pm = Path(__file__).resolve().parent.parent / "bin" / "pm"
        subprocess.Popen(
            [str(pm), "journal", "run"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True, env={**os.environ, "PM_HEADLESS": "1"},
        )
    except Exception as e:
        errors.record("journal.spawn", e)


def _safe(text: str, limit: int = 300) -> str:
    """Text from a child process on its way into a stored error: secrets redacted first, then cut."""
    return transcript.redact(text)[:limit]


def _failed_files() -> list[Path]:
    return sorted((_queue() / "failed").glob("*.json"))


def failed_jobs() -> list[tuple[str, dict]]:
    return [(p.stem, j) for p in _failed_files() if (j := state.read_dict(p))]


def failed_count() -> int:
    return len(_failed_files())


# ─── Daily budget ─────────────────────────────────────────────────────────────

def daily_cap() -> float:
    try:
        return float(os.environ.get("PM_FLOW_JOURNAL_DAILY_USD", DEFAULT_DAILY_USD))
    except ValueError:
        return DEFAULT_DAILY_USD


def spent_today() -> float:
    spent = state.read_dict(data_dir() / "journal-cost.json") or {}
    return float(spent.get("usd", 0)) if spent.get("day") == _today() else 0.0


def capped() -> bool:
    return spent_today() >= daily_cap()


def _record_cost(usd) -> None:
    if isinstance(usd, (int, float)) and not isinstance(usd, bool) and usd > 0:
        state.write_json(data_dir() / "journal-cost.json", {"day": _today(), "usd": round(spent_today() + usd, 6)})


def status() -> dict:
    return {
        "queued": [p.stem for p in _queued()],
        "running": [p.name[:-len(".json.running")] for p in sorted(_queue().glob("*.json.running"))],
        "failed": [(name, j.get("attempts"), j.get("last_error")) for name, j in failed_jobs()],
        "spent_today": spent_today(), "daily_cap": daily_cap(), "capped": capped(),
    }


# ─── Worker ───────────────────────────────────────────────────────────────────

def _acquire() -> int | None:
    fd = os.open(data_dir() / "journal.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def worker_busy() -> bool:
    fd = _acquire()
    if fd is None:
        return True
    os.close(fd)
    return False


def _recover_crashed_jobs() -> None:
    """With the worker lock held nothing is running, so a `.running` file is a job a worker died
    on. It counts as an attempt (a job that kills its worker must not run, and bill, forever);
    failed jobs that still have an attempt left go back to the queue."""
    queue = _dir("queue")
    for running in queue.glob("*.json.running"):
        job = state.read_dict(running) or {}
        job["attempts"] = job.get("attempts", 0) + 1
        job["last_error"] = "the worker died while running this job"
        target = _dir("queue", "failed") if job["attempts"] >= MAX_ATTEMPTS else queue
        state.write_json(target / running.name[:-len(".running")], job)
        running.unlink()
    for path in _failed_files():
        job = state.read_dict(path)
        if job is not None and job.get("attempts", 0) < MAX_ATTEMPTS:
            os.rename(path, queue / path.name)


def run() -> int:
    """Drain the queue until it is empty, so a job queued during the run is not left for the next
    hook. A second worker returns at once: the first one is already draining."""
    fd = _acquire()
    if fd is None:
        return 0
    try:
        _recover_crashed_jobs()
        while jobs := _queued():
            for job in jobs:
                if not _process(job):
                    return 0  # the daily budget is spent; the rest stay queued
        return 0
    finally:
        os.close(fd)


def _find_failed(name: str) -> Path | None:
    return next((p for p in _failed_files() if name in (p.stem, p.name) or p.stem.endswith(name)), None)


def retry(name: str) -> str | None:
    """Put a failed job back with a fresh attempt count. Returns "ran", "queued" (a worker is
    draining right now and will take it), or None when no failed job matches."""
    path = _find_failed(name)
    if path is None:
        return None
    job = state.read_dict(path) or {}
    job["attempts"] = 0
    job.pop("last_error", None)
    state.write_json(_dir("queue") / path.name, job)
    path.unlink()
    if worker_busy():
        return "queued"
    run()
    return "ran"


def drop(name: str) -> bool:
    """Forget a failed job and its step ledger."""
    path = _find_failed(name)
    if path is None:
        return False
    path.unlink()
    (_queue() / f"{path.stem}.steps.json").unlink(missing_ok=True)
    return True


def owns(session_id: str | None, project: str) -> tuple[int, str]:
    """Will the journaler log this Claude session in this project? (exit code, one line). Read-only:
    the claim is looked up, live or already ended, and nothing is refreshed or created."""
    if not session_id:
        return 2, "unknown: CLAUDE_CODE_SESSION_ID is not set"
    claim = sessions.get_claim(session_id, include_done=True)
    if not claim:
        return 1, "not owned: this session has no claim"
    bound, candidate = claim.get("bound"), claim.get("candidate")
    if not bound:
        return 1, "not owned: " + ("this session is only a candidate for a project" if candidate
                                   else "this session is not bound to a project")
    if os.path.realpath(bound) != os.path.realpath(project):
        return 1, f"not owned: this session is bound to another project ({bound})"
    if "oncall" in Path(bound).parts:
        return 1, "not owned: oncall projects are never journaled"
    if not claim.get("transcript_path"):
        return 1, "not owned: the claim has no transcript, so the journaler cannot log it"
    # The worker skips these two without a model call (see _run_job), so nobody would write the log.
    if not (Path(bound) / state.STATE_NAME).is_file():
        return 1, "not owned: the project has no .pm-state.json, so the journaler skips it"
    if not os.path.isfile(claim["transcript_path"]):
        return 1, "not owned: the transcript file does not exist, so the journaler skips it"
    return 0, f"owned: the journaler logs this session in {bound}"


def _process(job_path: Path) -> bool:
    """Run one job. False means the daily budget stopped it and the job is back in the queue."""
    running = job_path.with_name(job_path.name + ".running")
    try:
        os.rename(job_path, running)  # the claim: only one process can win this rename
    except FileNotFoundError:
        return True
    job = state.read_dict(running) or {}
    stem = job_path.name[:-len(".json")]
    steps = _queue() / f"{stem}.steps.json"
    try:
        _run_job(job, steps)
    except _Capped:
        os.rename(running, job_path)
        return False
    except Exception as e:
        errors.record("journal.job", e, context=f"job={stem}")
        job["attempts"] = job.get("attempts", 0) + 1
        job["last_error"] = _safe(f"{type(e).__name__}: {e}", 500)
        state.write_json(_dir("queue", "failed") / job_path.name, job)
        running.unlink(missing_ok=True)  # the step ledger stays: a retry resumes where this stopped
    else:
        running.unlink(missing_ok=True)
        steps.unlink(missing_ok=True)
    return True


# ─── One job ──────────────────────────────────────────────────────────────────

class _Ledger:
    """Per-job record: the chunk plan with each chunk's model result, and every step started and finished.

    The plan is fixed on the first run, so a retry (even over a transcript that has grown) sends
    the same chunks, reuses the results it has and marks seen only the uuids a model saw."""

    def __init__(self, path: Path):
        self.path = path
        self.data = state.read_dict(path) or {}
        self.data.setdefault("plan", None)
        self.data.setdefault("started", [])
        self.data.setdefault("done", [])
        if self.data["plan"] is None and self.data.get("result"):  # a ledger from before chunking
            self.data["plan"] = {"chunks": [{"text": None, "uuids": self.data.get("uuids", []),
                                             "result": self.data["result"]}], "omitted": []}

    def _save(self) -> None:
        state.write_json(self.path, self.data)

    def set_plan(self, chunks: list, omitted: list[str]) -> None:
        self.data["plan"] = {
            "chunks": [{"text": c.text, "uuids": list(c.uuids), "result": None} for c in chunks],
            "omitted": list(omitted),
        }
        self._save()

    def set_result(self, index: int, result: dict) -> None:
        self.data["plan"]["chunks"][index]["result"] = result
        self._save()

    def step(self, name: str, fn) -> None:
        if name in self.data["done"]:
            return
        if name not in self.data["started"]:
            self.data["started"].append(name)
        self._save()  # before the side effect; fn is idempotent, so a crash inside it is safe to redo
        fn()
        self.data["done"].append(name)
        self._save()


_MECHANICS = re.compile(r"(?i)\b(?:session|hook|context|agent|tool|prompt|transcript|claude)s?\b|\.claude\b|settings\.json")


def mechanics(text: str) -> bool:
    """Does the text talk about how the tooling ran instead of about the work? (I3's lexical filter)"""
    return _MECHANICS.search(text) is not None


def _run_job(job: dict, steps_path: Path) -> None:
    sid = job["session_id"]
    bound = job.get("bound") or job.get("project_dir")
    project = bound or job.get("candidate")
    if not project or "oncall" in Path(project).parts:  # I12: incidents are never journaled
        return
    project = Path(project)
    transcript_path = job.get("transcript_path")
    if not (project / state.STATE_NAME).is_file() or not transcript_path or not os.path.isfile(transcript_path):
        return

    key = project_key(project)
    sl = transcript.read_slice(transcript_path, _load_seen(key))
    ledger = _Ledger(steps_path)
    if ledger.data["plan"] is None:
        # The skip rules judge the job once, before anything is spent: a bound session earned one
        # prompt; a project that was only guessed from the cwd needs more.
        if not sl.chunks or sl.human_prompts < (1 if bound else 3):
            return
        ledger.set_plan(sl.chunks[-MAX_CHUNKS:], [u for c in sl.chunks[:-MAX_CHUNKS] for u in c.uuids])
    plan, day = ledger.data["plan"], job.get("day") or _today()
    bm_on = bm_writes_enabled()
    bm_project = bm_project_for(project) if bm_on else None

    if plan["omitted"]:  # the oldest chunks of a very long session are dropped, and the log says so
        ledger.step("omitted", lambda: (_apply_log(project, {**NO_LOG, "notes": [OMITTED_NOTE]}, day),
                                        _append_seen(key, plan["omitted"])))
    for i, chunk in enumerate(plan["chunks"]):
        if chunk["result"] is None:
            if capped():
                raise _Capped  # finished chunks are kept; the job resumes at this one
            ledger.set_result(i, validate(_run_child(chunk["text"])))
        result, items = chunk["result"], chunk["result"]["items"]
        eligible = [
            it for it in items
            if bm_on and it["kind"] in ("correction", "decision") and it["source"] == "human"
            and not mechanics(it["text"]) and gate.grounded(it["text"], it["quotes"], sl)
        ]
        unmapped = {text_hash(it["text"]) for it in eligible} if bm_on and bm_project is None else set()

        ledger.step(f"log:{i}", lambda result=result: _apply_log(project, result["log"], day))
        ledger.step(f"ledger:{i}", lambda items=items, unmapped=unmapped: _apply_ledger(key, sid, items, day, unmapped))
        if bm_project:
            for item in eligible:
                ledger.step(f"bm:{text_hash(item['text'])}", lambda item=item: _apply_bm(project, bm_project, item))
        ledger.step(f"seen:{i}", lambda chunk=chunk: _append_seen(key, chunk["uuids"]))


# ─── Seen uuids ───────────────────────────────────────────────────────────────

def _seen_path(key: str) -> Path:
    return _dir("seen-uuids") / f"{key}.txt"


def _load_seen(key: str) -> set[str]:
    try:
        return set(_seen_path(key).read_text().split())
    except OSError:
        return set()


def _append_seen(key: str, uuids: list[str]) -> None:
    path = _seen_path(key)
    try:
        merged = path.read_text().split()
    except OSError:
        merged = []
    have = set(merged)
    for uuid in uuids:
        if uuid not in have:
            have.add(uuid)
            merged.append(uuid)
    state.write_text(path, "\n".join(merged[-SEEN_KEEP:]) + "\n")


# ─── Child ────────────────────────────────────────────────────────────────────

def child_argv() -> list[str]:
    return [
        os.environ.get("PM_FLOW_CLAUDE", "claude"), "-p", "--safe-mode", "--tools", "",
        "--strict-mcp-config", "--no-session-persistence",
        "--model", os.environ.get("PM_FLOW_JOURNAL_MODEL", "sonnet"),
        "--max-budget-usd", os.environ.get("PM_FLOW_JOURNAL_BUDGET", "1.0"),
        "--output-format", "json",
        "--system-prompt", journal_prompt.SYSTEM_PROMPT,
        "--json-schema", journal_prompt.schema_json(),
    ]


def _child_env() -> dict:
    env = {k: v for k, v in os.environ.items() if k in CHILD_ENV_KEYS or k.startswith(CHILD_ENV_PREFIXES)}
    return {**env, "PM_HEADLESS": "1", "PM_DEPTH": "1"}


def _run_child(text: str) -> dict:
    """The locked-down model run (I6): transcript on stdin, empty scratch cwd, no tools, minimal env."""
    with tempfile.TemporaryDirectory(dir=_dir("scratch")) as scratch:
        p = subprocess.run(child_argv(), input=text, text=True, capture_output=True,
                           timeout=CHILD_TIMEOUT, cwd=scratch, env=_child_env())
    if p.returncode != 0:
        raise JournalError(f"claude exited {p.returncode}: {_safe(p.stderr.strip()[-300:])}")
    try:
        out = json.loads(p.stdout)
    except ValueError as e:
        raise JournalError(f"claude output is not JSON: {e}") from None
    if isinstance(out, dict):
        _record_cost(out.get("total_cost_usd"))  # spent whether or not the answer is usable
    if not isinstance(out, dict) or out.get("is_error"):
        raise JournalError(f"claude reported an error: {_safe(str(out))}")
    if not isinstance(out.get("structured_output"), dict):
        raise JournalError("claude returned no structured_output")
    return out["structured_output"]


_JS_URL = re.compile(r"(?i)\b(?:javascript|vbscript)\s*:")


def _neutralize(text: str) -> str:
    """Model text lands in markdown that people and tools render: no comments or tags that hide
    or truncate what follows, no images that fetch remote URLs, no script links. Plain URLs stay."""
    text = _JS_URL.sub("", text)
    text = text.replace("<", "&lt;").replace(">", "&gt;")
    return text.replace("![", "!\\[").replace("](", "]\\(")


def _clean(value, limit: int) -> str | None:
    """One safe line: secrets redacted, whitespace collapsed, markdown neutralized, capped."""
    if not isinstance(value, str):
        return None
    text = _neutralize(" ".join(transcript.redact(value).split()))[:limit]
    return text or None


def validate(raw) -> dict:
    """Strictly shape the model's answer; malformed entries are dropped, a malformed whole is rejected."""
    if not isinstance(raw, dict) or not isinstance(raw.get("log"), dict) or not isinstance(raw.get("items"), list):
        raise JournalError("model output does not match the schema")
    log_in = raw["log"]
    if not isinstance(log_in.get("focus", ""), str):
        raise JournalError("log.focus is not a string")
    log = {"focus": _clean(log_in.get("focus"), MAX_BULLET_CHARS) or ""}
    for key in ("decisions", "discoveries", "action_items", "notes"):
        values = log_in.get(key, [])
        if not isinstance(values, list):
            raise JournalError(f"log.{key} is not a list")
        log[key] = [t for t in (_clean(v, MAX_BULLET_CHARS) for v in values) if t][:MAX_BULLETS]

    items = []
    for entry in raw["items"]:
        if len(items) >= MAX_ITEMS:
            break
        if not isinstance(entry, dict):
            continue
        text = _clean(entry.get("text"), MAX_TEXT_CHARS)
        if not text or entry.get("kind") not in journal_prompt.KINDS or entry.get("source") not in journal_prompt.SOURCES:
            continue
        quotes = entry.get("quotes", [])
        items.append({
            "kind": entry["kind"], "text": text, "source": entry["source"],
            "quotes": [q for q in (_clean(q, MAX_QUOTE_CHARS) for q in quotes) if q][:MAX_QUOTES]
            if isinstance(quotes, list) else [],
        })
    return {"log": log, "items": items}


# ─── Implementation log ───────────────────────────────────────────────────────

def _dedupe_key(text: str) -> str:
    """Case, punctuation and spacing-insensitive form used to recognize a repeated statement."""
    return " ".join(re.sub(r"[^\w\s]", "", text.lower()).split())


def text_hash(text: str) -> str:
    return hashlib.sha1(_dedupe_key(text).encode()).hexdigest()[:16]


def _inside_comment(lines: list[str]) -> list[bool]:
    flags, open_ = [], False
    for line in lines:
        flags.append(open_ or "<!--" in line)
        if open_:
            open_ = "-->" not in line
        elif "<!--" in line:
            open_ = "-->" not in line[line.index("<!--"):]
    return flags


def _sessions_heading(lines: list[str]) -> int:
    """Index of `## Sessions`, created after the frontmatter and title when missing."""
    flags = _inside_comment(lines)
    for i, line in enumerate(lines):
        if not flags[i] and re.fullmatch(r"## Sessions\s*", line):
            return i
    at = 0
    if lines and lines[0].strip() == "---":
        closing = next((j for j in range(1, len(lines)) if lines[j].strip() == "---"), None)
        at = closing + 1 if closing is not None else 0
    k = at
    while k < len(lines) and not lines[k].strip():
        k += 1
    if k < len(lines) and lines[k].startswith("# "):
        at = k + 1
    lines[at:at] = ["", "## Sessions", ""]
    return at + 1


def _find_entry(lines: list[str], sessions_at: int, header: str) -> tuple[int, int] | None:
    flags = _inside_comment(lines)
    start = None
    for i in range(sessions_at + 1, len(lines)):
        if start is None:
            if not flags[i] and lines[i] == header:
                start = i
        elif flags[i] or lines[i].startswith("### ") or lines[i].startswith("## "):
            return start, i  # a comment block (the session template) is not part of the entry
    return (start, len(lines)) if start is not None else None


def _add_bullets(entry: list[str], section: str, bullets: list[str]) -> None:
    heading = f"#### {section}"
    if heading not in entry:
        while entry and not entry[-1].strip():
            entry.pop()
        entry += ["", heading, ""]
    at = entry.index(heading)
    end = next((j for j in range(at + 1, len(entry)) if entry[j].startswith("#### ")), len(entry))
    last = max((j for j in range(at + 1, end) if entry[j].strip()), default=at)
    entry[last + 1:last + 1] = [f"- {b}" for b in bullets]


def _apply_log(project: Path, log: dict, day: str) -> None:
    # Under the same per-project lock the state file uses, and through a symlinked log to its target.
    target = Path(os.path.realpath(project / "implementation-log.md"))
    with state.lock(project):
        text = target.read_text() if target.exists() else f"# {project.name} — Implementation log\n"
        lines = text.split("\n")
        sessions_at = _sessions_heading(lines)

        header = f"### Day: {day}"
        found = _find_entry(lines, sessions_at, header)
        if found is None:
            at = sessions_at + 1
            if at < len(lines) and not lines[at].strip():
                at += 1
            else:
                lines.insert(at, "")
                at += 1
            skeleton = [header, ""] + [line for sec in SECTIONS for line in (f"#### {sec}", "")]
            lines[at:at] = skeleton
            found = (at, at + len(skeleton))
        start, end = found

        entry = lines[start:end]
        existing = {_dedupe_key(line[2:]) for line in entry if line.startswith("- ")}
        wanted = {
            "Focus": [log["focus"]] if log["focus"] else [],
            "Decisions": log["decisions"], "Discoveries": log["discoveries"],
            "Action items": log["action_items"], "Notes": log["notes"],
        }
        for section in SECTIONS:
            fresh = []
            for bullet in wanted[section]:
                key = _dedupe_key(bullet)
                if key not in existing:
                    existing.add(key)
                    fresh.append(bullet)
            if fresh:
                _add_bullets(entry, section, fresh)
        lines[start:end] = entry
        state.write_text(target, "\n".join(lines))


def _apply_ledger(key: str, session_id: str, items: list[dict], day: str, unmapped: set[str]) -> None:
    """Append items to the day ledger, deduped by text hash. Items that qualified for a Basic Memory
    note but had no mapped project are marked `bm: unmapped` so they are not silently lost."""
    path = _dir("days", key) / f"{day}.json"
    data = state.read_dict(path) or {"items": []}
    have = {i.get("hash") for i in data["items"]}
    for item in items:
        digest = text_hash(item["text"])
        if digest not in have:
            have.add(digest)
            data["items"].append({**item, "session_id": session_id, "hash": digest,
                                  **({"bm": "unmapped"} if digest in unmapped else {})})
    state.write_json(path, data)


# ─── Basic Memory ─────────────────────────────────────────────────────────────

def bm_writes_enabled() -> bool:
    return os.environ.get("PM_FLOW_BM_WRITES") == "1"


def bm_project_for(project: Path) -> str | None:
    """The state file's bm_project label mapped through PM_BM_PROJECTS; None when unmapped."""
    try:
        label = state.read_json(project / state.STATE_NAME).get("bm_project")
    except (OSError, ValueError, AttributeError):
        return None
    pairs = (p.split("=", 1) for p in os.environ.get("PM_BM_PROJECTS", DEFAULT_BM_PROJECTS).split(",") if "=" in p)
    return dict((k.strip(), v.strip()) for k, v in pairs).get(label)


def _has_hash(text: str, digest: str) -> bool:
    if not text.startswith("---"):
        return False
    end = text.find("\n---", 3)
    return end > 0 and re.search(rf"^pm_hash:\s*{re.escape(digest)}\s*$", text[:end], re.M) is not None


def note_exists(digest: str) -> bool:
    """Is there a note with this hash under any project root's learnings/ or decisions/?"""
    for root in projects_roots():
        for sub in ("learnings", "decisions"):
            for path in (root / sub).rglob("*.md"):
                try:
                    if _has_hash(path.read_text(), digest):
                        return True
                except OSError:
                    pass
    return False


def note_title(text: str, digest: str) -> str:
    """Short form of the text plus a short hash: titles are unique, so a write is never refused as a duplicate."""
    short = " ".join(re.sub(r"[/\\:#]", " ", text).split())[:60].rstrip()
    return f"{short} {digest[:6]}"


def _note_content(item: dict, project_name: str, digest: str, extra: tuple = ()) -> tuple[str, str, str]:
    """(folder, title, content) of the note for an item: its text, quotes and any extra lines."""
    kind = item["kind"]
    body = ["## Observations", f"- [{kind}] {item['text']}", *extra]
    body += [f'- [quote] "{q}"' for q in item.get("quotes", [])]
    front = ["---", f"type: {kind}", f"project: {project_name}", f"pm_hash: {digest}", "status: active", "---"]
    folder = "learnings" if kind == "correction" else "decisions"
    return folder, note_title(item["text"], digest), "\n".join(front + ["", *body]) + "\n"


def _bm_write(bm_project: str, folder: str, title: str, content: str) -> None:
    env = dict(os.environ)
    if os.environ.get("PM_FLOW_BM_CONFIG_DIR"):
        env["BASIC_MEMORY_CONFIG_DIR"] = os.environ["PM_FLOW_BM_CONFIG_DIR"]
    p = subprocess.run(
        [os.environ.get("PM_FLOW_BM", "bm"), "tool", "write", "--project", bm_project,
         "--directory", folder, "--title", title, "--content", content],
        capture_output=True, text=True, timeout=BM_TIMEOUT, env=env,
    )
    if p.returncode != 0:
        raise JournalError(f"bm exited {p.returncode}: {_safe(p.stderr.strip()[-300:])}")


def _apply_bm(project: Path, bm_project: str, item: dict) -> None:
    """Write one grounded human item as a note. A failed write raises, so the step stays pending
    and the job is retried."""
    digest = text_hash(item["text"])
    if note_exists(digest):
        return
    folder, title, content = _note_content(item, project.name, digest)
    _bm_write(bm_project, folder, title, content)


def correction_text(wrong: str, right: str) -> str:
    return f"{wrong} → {right}"


def correct(wrong: str, right: str, context: str | None, project: Path) -> str:
    """`pm correct`: a human-sourced correction note (the person typed it, so it is not gated)."""
    item = {"kind": "correction", "text": correction_text(wrong, right), "source": "human", "quotes": []}
    extra = (f"- [wrong] {wrong}", f"- [right] {right}") + ((f"- [context] {context}",) if context else ())
    digest = text_hash(item["text"])
    folder, title, content = _note_content(item, project.name, digest, extra)
    if not bm_writes_enabled():
        return f"Basic Memory writes are off (set PM_FLOW_BM_WRITES=1). Would write {folder}/{title}:\n{content}"
    bm_project = bm_project_for(project)
    if bm_project is None:
        return "Skipped: the project's bm_project has no mapping in PM_BM_PROJECTS"
    if note_exists(digest):
        return f"Already recorded: {folder}/{title}"
    _bm_write(bm_project, folder, title, content)
    return f"Wrote {folder}/{title}"


# ─── Supersede ────────────────────────────────────────────────────────────────

def _note_path(ref: str) -> Path:
    """A note given as a file path or as a permalink (with or without its BM project prefix),
    under one of the project roots."""
    roots = projects_roots()
    candidate = Path(ref).expanduser()
    if not candidate.is_file():
        parts = ref.strip("/").removesuffix(".md").split("/")
        candidate = next((c for root in roots for i in range(len(parts))
                          if (c := root / ("/".join(parts[i:]) + ".md")).is_file()), candidate)
    real = Path(os.path.realpath(candidate))
    if not real.is_file() or not any(Path(os.path.realpath(r)) in real.parents for r in roots):
        raise JournalError(f"{ref}: not a note under a project root")
    return real


def _yaml_value(value: str) -> str:
    return value if re.fullmatch(r"[\w./~-]+", value) else json.dumps(value)


def _set_frontmatter(text: str, fields: dict[str, str]) -> str:
    if not text.startswith("---\n"):
        raise JournalError("note has no frontmatter")
    end = text.find("\n---", 3)
    if end < 0:
        raise JournalError("note frontmatter is not closed")
    lines = text[4:end].split("\n")
    for key, value in fields.items():
        entry = f"{key}: {_yaml_value(value)}"
        for i, line in enumerate(lines):
            if line.startswith(f"{key}:"):
                lines[i] = entry
                break
        else:
            lines.append(entry)
    return "---\n" + "\n".join(lines) + text[end:]


def supersede(old: str, new: str) -> str:
    path = _note_path(old)
    state.write_text(path, _set_frontmatter(path.read_text(), {"status": "superseded", "superseded_by": new}))
    return f"Superseded {path} by {new}"
