"""Read-only portfolio scans and separately reviewed single-field updates."""

import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import date, datetime

from pmflow import state
from pmflow.github_projects import (
    _FIELDS,
    BoardConfig,
    ConcurrentEdit,
    ConfigurationError,
    GitHubProjects,
    Item,
    MutationUncertain,
    ReadError,
    _check_cursor,
    _connection,
    _issue_parts,
    _object,
)
from pmflow.paths import data_dir
from pmflow.task_policy import (
    IDENTIFIER,
    TaskPolicy,
    _config_path,
    _path_value,
    _read_config,
)
from pmflow.task_store import TaskError, TaskStore
from pmflow.task_sync import _STATE_NAMES, _signature


def _column(key, name, kind):
    suffix, value = {
        "TEXT": ("Text", "text"), "DATE": ("Date", "date"),
        "SINGLE_SELECT": ("SingleSelect", "optionId name"),
    }[kind]
    return (f'{key}: fieldValueByName(name: "{name}") '
            f'{{ __typename ... on ProjectV2ItemField{suffix}Value {{ {value} }} }}')


# Fetch only the fixed PM columns, so there is no second, nested pagination limit.
_COLUMNS = "\n".join(_column(key, *field) for key, field in _FIELDS.items())
_ITEMS = """
    query PMPortfolio($owner: String!, $number: Int!, $after: String) {
      viewer { login }
      user(login: $owner) {
        projectV2(number: $number) {
          id number public closed viewerCanUpdate owner { ... on User { login } }
          items(first: 50, after: $after, archivedStates: [NOT_ARCHIVED]) {
            pageInfo { hasNextPage endCursor }
            nodes {
              id isArchived type project { id }
              content {
                __typename
                ... on DraftIssue { id }
                ... on Issue { id url state stateReason }
              }
              PM_COLUMNS
            }
          }
        }
      }
    }
""".replace("PM_COLUMNS", _COLUMNS)

_PULL = """
    query PMPortfolioPull($owner: String!, $repository: String!, $number: Int!) {
      repository(owner: $owner, name: $repository) {
        pullRequest(number: $number) { url state }
      }
    }
"""
_PULL_URL = re.compile(r"https://github\.com/([a-zA-Z0-9-]+)/([a-zA-Z0-9_.-]+)/pull/([1-9][0-9]{0,9})")
# Do not inherit any repository links or URL exceptions from the pilot.
_TEXT_POLICY = TaskPolicy("portfolio", (), (), frozenset(), {}, (), None, "")


def _destinations():
    path = _config_path().with_name("portfolio.toml")
    if stat.S_IMODE(path.lstat().st_mode) != 0o600:
        raise ConfigurationError("Portfolio configuration requires mode 0600")
    config = _read_config(path)
    if (set(config) != {"version", "login", "pin_cwd", "destinations"}
            or type(config["version"]) is not int or config["version"] != 1
            or not isinstance(config["destinations"], list) or not config["destinations"]):
        raise ConfigurationError("Invalid portfolio configuration")
    login = config["login"]
    pin = _path_value(config["pin_cwd"])
    if not pin.is_dir() or pin.parent == pin:
        raise ConfigurationError("Invalid pin directory")
    boards = []
    numbers, ids = set(), set()
    for dest in config["destinations"]:
        if (set(dest) != {"number", "project_id"} or dest["number"] in numbers or dest["project_id"] in ids
                or not re.fullmatch(r"PVT_[a-zA-Z0-9_-]{1,250}", dest["project_id"])):
            raise ConfigurationError("Invalid or duplicate portfolio destination")
        numbers.add(dest["number"])
        ids.add(dest["project_id"])
        boards.append(PortfolioBoard(BoardConfig(login, login, dest["number"], dest["project_id"], pin)))
    return boards


class PortfolioBoard(GitHubProjects):
    def _pull_state(self, url):
        match = _PULL_URL.fullmatch(url)
        if (not match or match[1].casefold() != self._config.login.casefold()
                or match[2] in (".", "..") or int(match[3]) > 2**31 - 1):
            return "UNVERIFIED"
        response = self._call(_PULL, {"owner": match[1], "repository": match[2], "number": int(match[3])})
        pull = _object(_object(response.get("repository")).get("pullRequest"))
        if str(pull.get("url")).casefold() != url.casefold() or pull.get("state") not in ("OPEN", "CLOSED", "MERGED"):
            raise ReadError("Pull request identity or state changed")
        return pull["state"]

    def scan(self, *, for_update=False):
        board = self._write_board() if for_update else self.verify()
        query = _ITEMS.replace("[NOT_ARCHIVED]", "[NOT_ARCHIVED, ARCHIVED]") if for_update else _ITEMS
        items = {}
        seen = set()
        after = None
        while True:
            project = self._verify_page(self._call(query, {
                "owner": self._config.login, "number": self._config.number, "after": after,
            }))
            if for_update and not project["viewerCanUpdate"]:
                raise ConfigurationError("Project update permission was revoked")
            page, after = _connection(project.get("items"))
            for row in page:
                item = self._parse_item(row, board)
                if (item.archived and not for_update) or item.id in items:
                    raise ReadError("Unexpected portfolio item")
                record = {"content_id": item.content_id, "values": {}}
                items[item.id] = record
                if item.archived:
                    record["archived"] = True
                if item.url:
                    if _issue_parts(item.url)[0] != self._config.login.casefold():
                        record["excluded"] = True
                        if for_update and row["task_key"] is not None:
                            record["values"]["task_key"] = self._read_value(row["task_key"], board.fields["task_key"])
                        continue
                    issue = row["content"]
                    if issue["state"] not in ("OPEN", "CLOSED"):
                        raise ReadError("Invalid issue state")
                    record.update(issue=item.url, issue_state=issue["state"], state_reason=issue["stateReason"])
                values = record["values"]
                for key, field in board.fields.items():
                    if row[key] is not None:
                        value = self._read_value(_object(row[key]), field)
                        if value is not None:
                            values[key] = value
                if not item.archived and values.get("state") == "En revisión" and values.get("evidence"):
                    record["pull_state"] = self._pull_state(values["evidence"])
            if after is None:
                return {"number": self._config.number, "items": items, "signature": _signature(self._config, board)}
            _check_cursor(after, seen)


def _review(board, previous, today):
    findings = []
    items = board["items"]
    keys = Counter(record["values"].get("task_key") for record in items.values())
    bound = {record["binding"]["key"]: item_id for item_id, record in previous.items() if "binding" in record}

    for item_id in sorted(items.keys() | previous.keys()):
        prior = previous.get(item_id)
        record = items.get(item_id)
        values = (record or prior)["values"]
        key = values.get("task_key")
        valid = key and IDENTIFIER.fullmatch(key)

        card = {"board": board["number"], "item_id": item_id, "key": key if valid else None}

        def flag(reason, action, card=card, **extra):
            findings.append({**card, "reason": reason, "action": action, **extra})

        if not record:
            items[item_id] = {**prior, "missing": True}
            flag("missing_item", "Check removal or archival before retiring the local reference.")
            continue
        if prior:
            for field in ("binding", "reference_values"):
                if field in prior:
                    record[field] = prior[field]
        if record.get("excluded"):
            flag("excluded_issue", "Check the linked issue owner. No external repository was queried.")
            continue
        if not valid:
            flag("missing_key" if not key else "invalid_key", "Review the key on the existing card.")
        elif keys[key] > 1 or bound.get(key, item_id) != item_id:
            flag("duplicate_key", "Resolve duplicate keys on this board before adoption.")
        elif values.get("publication") == "Confirmada":
            record.setdefault("binding", {"key": key, "content_id": record["content_id"]})

        binding = record.get("binding")
        if binding and (binding["key"] != key or binding["content_id"] != record["content_id"]):
            flag("identity_changed", "Verify the original PM key and linked content before relinking.")
        if prior and not prior.get("excluded"):
            reference = prior.get("reference_values", prior["values"])
            changes = sorted(k for k in _FIELDS if reference.get(k) != values.get(k))
            if changes:
                record["reference_values"] = reference
                flag("fields_changed", "Compare changed fields with the local plan.", fields=changes)
            else:
                record.pop("reference_values", None)
        if values.get("publication") != "Confirmada":
            flag("unconfirmed", "Review the publication before using this card.")
        if not values.get("state"):
            flag("missing_state", "Assign a verified PM state.")
        if values.get("state") != "Terminada":
            if not values.get("next_step"):
                flag("missing_next_step", "Record the next step.")
            if values.get("followup_on") and date.fromisoformat(values["followup_on"]) < today:
                flag("overdue", "Check progress and set a new follow-up date.")
            if record.get("issue_state") == "CLOSED":
                if record.get("state_reason") == "COMPLETED":
                    flag("issue_completed", "Verify completion and propose Terminada.")
                else:
                    flag("issue_closed", "Check why the issue closed before changing its PM state.")
        elif record.get("issue_state") == "OPEN":
            flag("issue_open", "Check whether the task needs reopening.")
        pull = record.get("pull_state")
        if pull == "MERGED":
            flag("pr_merged", "Verify the merged result and propose Terminada.")
        elif pull == "CLOSED":
            flag("pr_closed", "Check for a replacement PR or replan the work.")
        elif pull == "UNVERIFIED":
            flag("unverified_evidence", "Review evidence outside the pinned personal PR scope.")
    return findings


@contextmanager
def _snapshot(root, login):
    path = root / "portfolio.json"
    flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(root / "portfolio.lock", flags, 0o600), "a") as lock:
        if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
            raise ValueError("Untrusted portfolio lock")
        state.flock_exclusive(lock.fileno(), 0, "portfolio")
        try:
            TaskStore._check_file(path)
        except FileNotFoundError:
            old = {"boards": {}}
        else:
            old = state.read_json(path)
            if old["version"] != 1 or old["login"] != login:
                raise ValueError("Portfolio account changed")
        yield path, old


def reconcile(*, dry_run=False, accept_fields=None):
    boards = _destinations()
    login = boards[0]._config.login
    root = data_dir()
    snapshot = {"version": 1, "login": login, "boards": {}}
    findings = []
    count = 0
    today = datetime.now().astimezone().date()
    with _snapshot(root, login) as (path, old):
        previous = _object(old["boards"])
        for source in boards:
            project_id = source._config.project_id
            board = source.scan()
            count += len(board["items"])
            prior = previous.get(project_id, {})
            if prior and prior["number"] != board["number"]:
                raise ValueError("Portfolio destination changed")
            findings.extend(_review(board, prior.get("items", {}), today))
            snapshot["boards"][project_id] = board
        token = None
        if any(f["reason"] == "fields_changed" for f in findings):
            token = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
        if accept_fields is not None:
            if dry_run or not token or accept_fields != old.get("review_token") or accept_fields != token:
                raise ConfigurationError("Review token is missing or stale")
            for board in snapshot["boards"].values():
                for record in board["items"].values():
                    if not record.get("missing") and not record.get("excluded"):
                        record.pop("reference_values", None)
            findings = [f for f in findings if f["reason"] != "fields_changed"]
            token = None
        if not dry_run:
            snapshot["review_token"] = token
            snapshot["findings"] = findings
            snapshot["checked_on"] = today.isoformat()
            state.write_json(path, snapshot)
    return {"ok": True, "boards": len(boards), "items": count, "dry_run": dry_run,
            "overdue": sum(f["reason"] == "overdue" for f in findings), "findings": findings,
            "review_token": None if dry_run else token}


def _unique(items, key):
    matches = [(item_id, row) for item_id, row in items.items()
               if key in (row["values"].get("task_key"), row.get("binding", {}).get("key"))]
    if len(matches) != 1:
        raise TaskError("ambiguous_card", "Review missing or duplicate portfolio keys.")
    item_id, row = matches[0]
    if (row.get("missing") or row.get("excluded") or row.get("archived") or "reference_values" in row
            or row["values"].get("publication") != "Confirmada" or row["values"].get("task_key") != key
            or sum(other["content_id"] == row["content_id"] for other in items.values()) != 1):
        raise TaskError("unavailable_card", "Check card identity, publication and pending changes.")
    return item_id, row


def _exclude_legacy(path, item):
    # A legacy card could have had its visible key edited on GitHub.
    try:
        TaskStore._check_file(path)
    except FileNotFoundError:
        return
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        mode = db.execute("SELECT value FROM task_settings WHERE name='sync_mode'").fetchone()
        if not mode or mode[0] not in ("manual", "auto"):
            raise TaskError("paused", "Task synchronization is paused.")
        linked = db.execute("SELECT 1 FROM tasks WHERE issue_url=? COLLATE NOCASE", (item.url,)).fetchone()
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='task_deliveries'").fetchone():
            linked = linked or db.execute("SELECT 1 FROM task_deliveries WHERE item_id=? OR content_id=?",
                                          (item.id, item.content_id)).fetchone()
        if linked:
            raise TaskError("legacy_task", "Use the task outbox for this item.")


def _change(row, field, value):
    values = row["values"]
    if field == "next_step":
        value = _TEXT_POLICY.text(field, value)
    elif field == "state" and value in _STATE_NAMES:
        value = _STATE_NAMES[value]
    else:
        raise TaskError("invalid_field", "Only state and next step changes are supported.")
    target = {**values, field: value}
    current = values.get("state")
    status = target["state"]
    evidence = target.get("evidence", "").strip()
    if status == "Terminada" and row.get("issue"):
        evidence = row.get("issue_state") == "CLOSED" and row.get("state_reason") == "COMPLETED"
    if (current not in _STATE_NAMES.values() or current == "Terminada" or values.get(field) == value
            or (status != "Terminada" and not target.get("next_step", "").strip())
            or (status == "Bloqueada" and not (target.get("blocker", "").strip() and target.get("unblock", "").strip()))
            or (status == "Pausada" and not target.get("pause_reason", "").strip())
            or (status in ("En revisión", "Terminada") and not evidence)):
        raise TaskError("invalid_change", "Check status and supporting fields before updating this card.")
    return value


def _recover(source, intent, review, key):
    config = source._config
    if (intent.get("status") != "uncertain" or intent["owner"] != config.login
            or intent["project_id"] != config.project_id or intent["board"] != config.number or intent["key"] != key):
        raise TaskError("missing_attempt", "No uncertain update matches this destination.")
    item_id, record = _unique(source.scan(for_update=True)["items"], key)
    digest = hashlib.sha256(json.dumps(record["values"], sort_keys=True).encode()).hexdigest()
    if (item_id != intent["item_id"] or record["content_id"] != intent["content_id"]
            or digest != intent["expected_fields"]):
        raise MutationUncertain("The observed card does not confirm the attempted update.")
    state.write_json(review, {**intent, "status": "recovered"})
    return {"ok": True, "board": config.number, "key": key, "item_id": item_id, "status": "recovered"}


def _check_issue(items, item_id, row, key):
    if items.get(item_id) != row:
        raise TaskError("changed_card", "Check the issue identity, state and managed fields.")
    for other_id, other in items.items():
        if other_id == item_id:
            continue
        binding = other.get("binding", {})
        if (key in (other["values"].get("task_key"), binding.get("key"),
                    other.get("reference_values", {}).get("task_key"))
                or row["content_id"] in (other["content_id"], binding.get("content_id"))
                or other.get("issue", "").casefold() == row["issue"].casefold()):
            raise TaskError("ambiguous_card", "Resolve duplicate issue or key references before adoption.")


def _link_step(saved, link, intent, recover):
    item_id = link["item_id"]
    current = saved["items"].get(item_id)
    if not current or "signature" not in saved:
        raise TaskError("missing_snapshot", "Scan the existing issue card first.")
    fields = list(link["fields"].items())
    key = link["fields"]["task_key"]
    plan = {**link, "signature": saved["signature"], "content_id": current["content_id"],
            "state_reason": current.get("state_reason")}
    count = intent.get("verified_steps", 0)
    if (count or recover) and intent.get("link") != plan:
        raise TaskError("link_pending", "Finish the existing issue link before starting another.")
    if recover and intent.get("status") != "uncertain":
        raise TaskError("missing_attempt", "No uncertain link matches this destination.")
    if type(count) is not int or not 0 <= count < len(fields):
        raise TaskError("invalid_review", "Invalid link progress.")

    # A scan between sends can only have observed a prefix verified by this journal.
    prefixes = [dict(fields[:n]) for n in range(count + 1 + int(recover))]
    row = {"content_id": plan["content_id"], "issue": link["issue"], "issue_state": "OPEN",
           "state_reason": plan["state_reason"], "values": prefixes[-1]}
    snapshot = {**row, "values": current["values"]}
    if current["values"] not in prefixes:
        raise TaskError("changed_card", "Only a blank issue or verified progress can be linked.")
    reference = current.get("reference_values")
    if reference in prefixes[:prefixes.index(current["values"])]:
        snapshot["reference_values"] = reference
    if recover and current["values"] == dict(fields):
        snapshot["binding"] = {"key": key, "content_id": row["content_id"]}
    _check_issue(saved["items"], item_id, snapshot, key)
    field, value = fields[count]
    return row, field, value, {"link": plan, "verified_steps": count}


def link_issue(number, key, item_id, issue_url, status, next_step, *, apply=None, recover=False):
    if status not in ("pending", "in_progress") or not item_id.strip():
        raise TaskError("invalid_change", "Specify the existing issue item and an active state.")
    fields = {"task_key": _TEXT_POLICY.text("task_key", key), "state": _STATE_NAMES[status],
              "next_step": _TEXT_POLICY.text("next_step", next_step), "publication": "Confirmada"}
    link = {"item_id": item_id, "issue": issue_url, "fields": fields}
    return _write(number, key, None, None, apply, recover, link)


def update(number, key, field, value, *, apply=None, recover=False):
    return _write(number, key, field, value, apply, recover, None)


def _save_attempt(path, attempt):
    if "link" in attempt and (attempt.get("verified_steps") or attempt["status"] == "uncertain"):
        # Older clients block previews on uncertain and cannot recover a null key.
        attempt = {**attempt, "status": "uncertain", "link_status": attempt["status"], "key": None}
    state.write_json(path, attempt)


def _write(number, key, field, value, apply, recover, link):
    if not IDENTIFIER.fullmatch(key) or re.fullmatch(r"PM-[0-9]+", key, re.IGNORECASE):
        raise TaskError("invalid_key", "Use a non-pilot portfolio key.")
    sources = _destinations()
    source = next((s for s in sources if s._config.number == number), None)
    if not source:
        raise ConfigurationError("Board is not enrolled")
    config = source._config
    configs = [s._config for s in sources]
    root = data_dir()
    review = root / "portfolio-write.json"
    store = TaskStore(root / "tasks.sqlite3")
    with _snapshot(root, config.login) as (_, snapshot), store.dispatch_lock(config.project_id):
        try:
            TaskStore._check_file(review)
        except FileNotFoundError:
            intent = {}
        else:
            intent = state.read_json(review)
            if "link_status" in intent:
                intent["status"] = intent.pop("link_status")
                intent["key"] = intent["link"]["fields"]["task_key"]
        if recover and apply is not None:
            raise TaskError("invalid_review", "Recovery cannot send a change.")
        if intent.get("status") == "uncertain" and (not recover or bool(link) != ("link" in intent)):
            raise MutationUncertain("Verify the last attempt before another send")
        if not link and intent.get("verified_steps"):
            raise TaskError("link_pending", "Finish the existing issue link before editing another card.")
        if recover and not link:
            return _recover(source, intent, review, key)
        if apply is not None and (intent.get("status") != "preview" or intent.get("token") != apply):
            raise TaskError("invalid_review", "Preview the update before applying it.")
        saved = snapshot["boards"].get(config.project_id)
        if not saved or saved["number"] != number:
            raise TaskError("missing_snapshot", "Run a portfolio scan first.")
        progress = {}
        if link:
            if _issue_parts(link["issue"])[0] != config.login.casefold():
                raise ConfigurationError("Only the pinned owner's issues can be linked")
            item_id = link["item_id"]
            row, field, value, progress = _link_step(saved, link, intent, recover)
        else:
            item_id, row = _unique(saved["items"], key)
            if row.get("binding") != {"key": key, "content_id": row["content_id"]}:
                raise TaskError("unbound_card", "Review this card's original binding.")
            value = _change(row, field, value)
        item = Item(item_id, row["content_id"], "Issue" if row.get("issue") else "DraftIssue",
                    row.get("issue"), False, row["values"])
        _exclude_legacy(store.path, item)
        fresh = source.scan(for_update=True)

        def check(board):
            if link:
                if board["signature"] != saved["signature"]:
                    raise ConfigurationError("Project configuration changed since the scan")
                _check_issue(board["items"], item_id, row, key)
            else:
                match, observed = _unique(board["items"], key)
                if match != item_id or {**observed, "binding": row["binding"]} != row:
                    raise TaskError("changed_card", "Refresh the portfolio before reviewing the change.")

        summary = {"owner": config.login, "board": number, "project_id": config.project_id, "key": key,
                   "item_id": item_id, "field": field, "value": value, **progress}

        def finish(status):
            if link:
                if field == "publication":
                    summary.pop("verified_steps")
                else:
                    summary["verified_steps"] += 1
            result = {**summary, "status": status}
            try:
                _save_attempt(review, result)
            except OSError:
                raise MutationUncertain("Could not persist the confirmed response") from None
            return {"ok": True, **result}

        if recover:
            digest = hashlib.sha256(json.dumps(item.values, sort_keys=True).encode()).hexdigest()
            if any(intent.get(k) != v for k, v in summary.items()) or intent["expected_fields"] != digest:
                raise MutationUncertain("Check the original issue link attempt")
            try:
                check(fresh)
            except TaskError:
                raise MutationUncertain("The issue does not confirm the attempted link") from None
            return finish("recovered")
        check(fresh)
        nonce = secrets.token_hex(16) if apply is None else intent["nonce"]
        digest = [nonce, [str(c) for c in configs], fresh["signature"], row, summary]
        token = hashlib.sha256(json.dumps(digest, sort_keys=True).encode()).hexdigest()
        if apply is None:
            _save_attempt(review, {**summary, "nonce": nonce, "token": token, "status": "preview"})
            return {"ok": True, **summary, "status": "preview", "review_token": token}
        if token != apply:
            raise TaskError("invalid_review", "The requested change no longer matches the review.")

        expected = replace(item, values={**item.values, field: value})
        expected_fields = hashlib.sha256(json.dumps(expected.values, sort_keys=True).encode()).hexdigest()

        def before_send():
            final = source.scan(for_update=True)
            if [s._config for s in _destinations()] != configs or final["signature"] != fresh["signature"]:
                raise ConfigurationError("Destination changed")
            check(final)
            _exclude_legacy(store.path, item)
            _save_attempt(review, {**summary, "status": "uncertain", "content_id": item.content_id,
                                   "expected_fields": expected_fields})

        actual = source.set_field(item_id, field, value, expected=item, before_send=before_send)
        if actual != expected:
            raise MutationUncertain("Check the full card after the attempted write")
        return finish("confirmed")


def dispatch(args):
    try:
        if args.command == "portfolio-update":
            field = "state" if args.state is not None else "next_step"
            result = update(args.number, args.key, field, getattr(args, field), apply=args.apply, recover=args.recover)
        elif args.command == "portfolio-link-issue":
            result = link_issue(args.number, args.key, args.item_id, args.issue_url, args.state, args.next_step,
                                apply=args.apply, recover=args.recover)
        else:
            result = reconcile(dry_run=args.dry_run, accept_fields=args.accept_fields)
    except TaskError as exc:
        result = {"ok": False, "error": exc.code}
    except MutationUncertain:
        result = {"ok": False, "error": "mutation_uncertain"}
    except ConcurrentEdit:
        result = {"ok": False, "error": "changed_card"}
    except ConfigurationError:
        result = {"ok": False, "error": "portfolio_configuration"}
    except (ReadError, KeyError, TypeError, ValueError, OSError, RuntimeError, AttributeError,
            state.LockBusy, sqlite3.Error):
        result = {"ok": False, "error": "portfolio_unavailable"}
    print(json.dumps(result, ensure_ascii=False, indent=None if args.json_output else 2))
    if not result["ok"]:
        raise SystemExit(1)
