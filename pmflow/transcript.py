"""Reduce a Claude Code transcript to a journal slice.

Human text has three sources (FLOW I7): plain `type: user` entries, `queue-operation`
enqueues, and free-text AskUserQuestion answers. Everything else is non-human and is kept
only so the quote gate can reject quotes that also appear there.
"""
import hashlib
import json
import re
from dataclasses import dataclass, field

ASSISTANT_CHARS = 1500
TOOL_ARG_CHARS = 300
HUMAN_ITEM_CHARS = 4000  # per prompt in `reduced`; human_texts keep the full text for the quote gate

_STRIP_TAGS = (
    "task-notification", "agent-message", "teammate-message", "cross-session-message",
    "system-reminder", "command-name", "command-message", "command-args",
    "local-command-stdout", "local-command-stderr", "pasted_content",
    "bash-input", "bash-stdout", "bash-stderr",
)
_TAG_RE = re.compile(r"<(%s)(?:\s[^>]*)?>(.*?)</\1\s*>" % "|".join(_STRIP_TAGS), re.S)
# An opening tag with no closing tag: drop to the end rather than leak its body as human text.
_OPEN_TAG_RE = re.compile(r"<(?:%s)(?:\s[^>]*)?>.*" % "|".join(_STRIP_TAGS), re.S)

_SECRET_KEY = r"(?:token|secret|password|passwd|api[_-]?key|access[_-]?key|private[_-]?key)"
_WORD = r"[\w.-]{0,64}"  # bounded so a long run of key-like characters stays linear
_VALUE = r"(?:\\?[\"'][^\"'\\\r\n]*\\?[\"']|[^\s,;\"'\\]+)"
_REDACTED = r"\1[REDACTED]"
_REDACTIONS = (
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S),
     "[REDACTED]"),
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]{1,20}://)[^\s/@]+@"), r"\1[REDACTED]@"),
    (re.compile(r"(?i)(\b(?:proxy-)?authorization[\\\"']*\s*[:=]\s*)[^\r\n]*"), _REDACTED),
    (re.compile(r"(?i)(\b(?:set-)?cookie[\\\"']*\s*[:=]\s*)[^\r\n]*"), _REDACTED),
    (re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9._~+/=-]+"), _REDACTED),
    (re.compile(r"(?i)(--(?:password|passwd|token|with-token|secret|api-key|access-token|auth-token)(?:\s+|=))"
                r"(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|\S+)"), _REDACTED),
    (re.compile(r"(\s(?:-u|--user)\s+)(?:\"[^\"\s]*:[^\"]*\"|'[^']*:[^']*'|[^\s:]+:\S+)"), _REDACTED),
    (re.compile(r"(\b[A-Z][A-Z0-9_]*(?:URL|URI|DSN)\s*=\s*)(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|\S+)"), _REDACTED),
    # `password: two words here`: the rest of the line, since the value may hold spaces.
    (re.compile(r"(?i)(\b" + _WORD + r"(?:password|passwd|passphrase)" + _WORD + r"[\\\"']*\s*:\s*)"
                r"(?![\\\"'])[^\r\n]+"), _REDACTED),
    (re.compile(r"(?i)(\b" + _WORD + _SECRET_KEY + _WORD + r"[\\\"']*\s*[:=]\s*)" + _VALUE), _REDACTED),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), "[REDACTED]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), "[REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), "[REDACTED]"),
    (re.compile(r"\b[sr]k_(?:live|test)_[A-Za-z0-9]{10,}"), "[REDACTED]"),
    (re.compile(r"\bxox[abpr]-[A-Za-z0-9-]{10,}"), "[REDACTED]"),
    (re.compile(r"\bxapp-[A-Za-z0-9-]{10,}"), "[REDACTED]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED]"),
    (re.compile(r"\bASIA[0-9A-Z]{16}\b"), "[REDACTED]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{35}"), "[REDACTED]"),
    (re.compile(r"\bnpm_[A-Za-z0-9]{20,}"), "[REDACTED]"),
    (re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}"), "[REDACTED]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"), "[REDACTED]"),
)


def redact(text: str) -> str:
    for pattern, repl in _REDACTIONS:
        text = pattern.sub(repl, text)
    return text


@dataclass
class Chunk:
    """Consecutive lines of the reduced transcript that fit one model call, and the uuids it covers."""
    text: str
    uuids: list


@dataclass
class Slice:
    reduced: str = ""
    human_texts: list = field(default_factory=list)
    nonhuman_texts: list = field(default_factory=list)
    uuids: list = field(default_factory=list)
    human_prompts: int = 0
    # The whole reduced transcript split into chunks of at most max_chars, nothing dropped.
    # `reduced` keeps the single capped text for callers that make one call.
    chunks: list = field(default_factory=list)


# A frame-led block is machine output (agent hand-backs, cross-session messages): never human.
_FRAME_LED = re.compile(
    r"<\\?(?:task-notification|agent-message|teammate-message|cross-session-message)|Another Claude session")


def _enqueue_is_human(content: str) -> bool:
    return not _FRAME_LED.match(content.lstrip())


def _one_line(text: str) -> str:
    """Keep each message on one line so only the real prefix starts a line in `reduced`."""
    return text.replace("\r", "").replace("\n", "\\n")


def _strip_tagged(text: str):
    """Return (human text, stripped inner texts)."""
    removed = [m.group(2) for m in _TAG_RE.finditer(text)]
    text = _TAG_RE.sub("", text)
    m = _OPEN_TAG_RE.search(text)
    if m:
        removed.append(m.group(0))
        text = text[:m.start()]
    return text.strip(), removed


def _strings(value):
    """All string leaves of a JSON value."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[:limit] + "…"


def _block_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content
                         if isinstance(b, dict) and b.get("type") == "text")
    return ""


_ANSWER_TAIL = re.compile(r"(?s)\s*(?:selected preview:|user notes:).*$")


def _split_answer(answer: str, labels):
    """Split an AskUserQuestion answer into (chosen option labels, free text)."""
    chosen = []
    rest = _ANSWER_TAIL.sub("", answer).strip()
    while rest:
        for label in sorted(labels, key=len, reverse=True):
            if rest == label or rest.startswith(label + ", "):
                chosen.append(label)
                rest = rest[len(label):].lstrip(", ").strip()
                break
        else:
            break
    return chosen, rest


def _parse_answers_text(text: str, questions):
    """Fallback when toolUseResult has no answers dict: `"<question>"="<answer>", ...`."""
    marks = []
    for q in questions:
        key = '"%s"="' % q
        i = text.find(key)
        if i >= 0:
            marks.append((i, i + len(key), q))
    marks.sort()
    answers = {}
    for n, (_, end, q) in enumerate(marks):
        stop = marks[n + 1][0] if n + 1 < len(marks) else len(text)
        chunk = text[end:stop]
        if n + 1 < len(marks):
            chunk = re.sub(r'",\s*$', "", chunk)
        else:
            chunk = re.split(r'"\.\s+(?:Read the answers|You can now)', chunk)[0].rstrip('"')
        answers[q] = chunk
    return answers


def _ask_answers(block, entry, ask_questions):
    """Return list of (is_human, text) from an AskUserQuestion tool_result."""
    tur = entry.get("toolUseResult")
    questions = ask_questions
    if not questions and isinstance(tur, dict):
        questions = [q for q in tur.get("questions", []) if isinstance(q, dict)]
    text = _block_text(block.get("content"))
    answers = tur.get("answers") if isinstance(tur, dict) else None
    if not isinstance(answers, dict):
        if block.get("is_error") or not text.startswith("The user answered"):
            return [(False, text)]
        answers = _parse_answers_text(text, [q.get("question", "") for q in questions])
    out = []
    qmap = {q.get("question"): q for q in questions}
    for question, answer in answers.items():
        if not isinstance(answer, str):
            continue
        labels = [o.get("label", "") for o in (qmap.get(question) or {}).get("options", [])
                  if isinstance(o, dict) and o.get("label")]
        chosen, free = _split_answer(answer, labels)
        out.extend((False, c) for c in chosen)
        if free:
            out.append((True, free))
    return out


def _chunk(texts: list, owners: list, uuids: list, positions: list, max_chars: int) -> list:
    """Split the lines, in order, into chunks of at most max_chars (a line is never split; one that is
    longer than max_chars is clipped). An entry belongs to the chunk of its last line, so marking a
    chunk's uuids seen means everything of those entries has been sent."""
    if not texts:
        return []
    texts = [t[:max_chars] for t in texts]
    spans, start, size = [], 0, 0
    for i, t in enumerate(texts):
        if i > start and size + len(t) + 1 > max_chars:
            spans.append((start, i))
            start, size = i, len(t)
        else:
            size += len(t) + (1 if i > start else 0)
    spans.append((start, len(texts)))

    chunk_of = [c for c, (a, b) in enumerate(spans) for _ in range(a, b)]
    last_line = {owner: i for i, owner in enumerate(owners)}
    groups = [[] for _ in spans]
    for j, uuid in enumerate(uuids):
        if j in last_line:
            c = chunk_of[last_line[j]]
        else:  # an entry with no lines goes with the line that follows it, or the last chunk
            c = chunk_of[positions[j]] if positions[j] < len(texts) else len(spans) - 1
        groups[c].append(uuid)
    return [Chunk("\n".join(texts[a:b]), groups[c]) for c, (a, b) in enumerate(spans)]


def read_slice(transcript_path: str, seen: set, max_chars: int = 60_000) -> Slice:
    with open(transcript_path, "rb") as fh:
        raw = fh.read()
    lines = raw.split(b"\n")
    lines.pop()  # trailing partial line, or "" after a final newline

    sl = Slice()
    consumed = set(seen)
    items = []  # (text, is_human)
    owners = []  # per item: index into sl.uuids of the entry it came from
    positions = []  # per uuid: how many items came before its entry
    ask = {}  # tool_use_id -> questions

    def add(text, is_human):
        items.append((text, is_human))
        owners.append(len(sl.uuids) - 1)

    def human(text):
        text = redact(text)
        sl.human_texts.append(text)
        sl.human_prompts += 1
        add("USER: " + _clip(text, HUMAN_ITEM_CHARS), True)

    def nonhuman(*texts):
        sl.nonhuman_texts.extend(redact(t) for t in texts if t and t.strip())

    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        kind = entry.get("type")
        if kind == "queue-operation":
            content = entry.get("content")
            if entry.get("operation") != "enqueue" or not isinstance(content, str):
                continue
            uuid = entry.get("uuid") or "queue:%s:%s" % (
                entry.get("timestamp", ""), hashlib.sha1(content.encode()).hexdigest()[:12])
        elif kind in ("user", "assistant"):
            uuid = entry.get("uuid")
        else:
            continue
        if not uuid or uuid in consumed:
            continue
        consumed.add(uuid)
        sl.uuids.append(uuid)
        positions.append(len(items))

        if kind == "queue-operation":
            if not _enqueue_is_human(content):
                nonhuman(content)
                continue
            text, removed = _strip_tagged(content)
            nonhuman(*removed)
            if text:
                human(text)
            continue

        content = (entry.get("message") or {}).get("content")
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else (
            [b for b in content if isinstance(b, dict)] if isinstance(content, list) else [])
        sidechain = bool(entry.get("isSidechain"))

        if kind == "assistant":
            for b in blocks:
                if b.get("type") == "text":
                    nonhuman(b.get("text", ""))
                    if not sidechain and b.get("text", "").strip():
                        add("ASSISTANT: " + _clip(redact(b["text"]), ASSISTANT_CHARS), False)
                elif b.get("type") == "tool_use":
                    inp = b.get("input") or {}
                    nonhuman(*_strings(inp))
                    if b.get("name") == "AskUserQuestion" and isinstance(inp, dict):
                        ask[b.get("id")] = [q for q in inp.get("questions", []) if isinstance(q, dict)]
                    if sidechain:
                        continue
                    arg = ""
                    if isinstance(inp, dict):
                        for key in ("command", "file_path", "pattern", "url", "query", "path", "description"):
                            if isinstance(inp.get(key), str):
                                arg = inp[key]
                                break
                    add("TOOL %s: %s" % (b.get("name", "?"), _clip(redact(arg), TOOL_ARG_CHARS)), False)
            continue

        # user entry
        # Only a typed prompt carries origin.kind == "human"; frames, bash-mode output, command
        # tags, compaction summaries and `claude -p` prompts do not, so a missing origin is non-human.
        origin = entry.get("origin")
        is_plain = (not (entry.get("isMeta") or entry.get("isCompactSummary") or sidechain
                         or "toolUseResult" in entry)
                    and isinstance(origin, dict) and origin.get("kind") == "human")
        for b in blocks:
            if b.get("type") == "tool_result":
                if b.get("tool_use_id") in ask:
                    for is_human, text in _ask_answers(b, entry, ask[b["tool_use_id"]]):
                        if is_human and not sidechain:
                            human(text)
                        else:
                            nonhuman(text)
                            if not sidechain:
                                add("ANSWER (option chosen): " + _clip(redact(text), TOOL_ARG_CHARS), False)
                else:
                    nonhuman(_block_text(b.get("content")))
            elif b.get("type") == "text":
                text, removed = _strip_tagged(b.get("text", ""))
                nonhuman(*removed)
                if is_plain and text and not text.startswith("[Request interrupted by user"):
                    human(text)
                else:
                    nonhuman(text)

    items = [(_one_line(t), h) for t, h in items]
    sl.chunks = _chunk([t for t, _ in items], owners, sl.uuids, positions, max_chars)
    total = sum(len(t) + 1 for t, _ in items)
    # Hard cap: drop the oldest non-human lines first, then the oldest human ones.
    for want_human in (False, True):
        keep = [True] * len(items)
        for i, (t, is_human) in enumerate(items):
            if total <= max_chars:
                break
            if is_human == want_human:
                keep[i] = False
                total -= len(t) + 1
        items = [it for it, k in zip(items, keep) if k]
    sl.reduced = "\n".join(t for t, _ in items)[:max_chars]
    return sl
