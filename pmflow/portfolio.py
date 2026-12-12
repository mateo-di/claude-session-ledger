"""Read-only reconciliation of explicitly enrolled personal GitHub Projects."""

import hashlib
import json
import os
import re
import stat
from collections import Counter
from datetime import date, datetime

from pmflow import state
from pmflow.github_projects import (
    _FIELDS,
    BoardConfig,
    ConfigurationError,
    GitHubProjects,
    ReadError,
    _check_cursor,
    _connection,
    _issue_parts,
    _object,
)
from pmflow.paths import data_dir
from pmflow.task_policy import IDENTIFIER, _config_path, _path_value, _read_config
from pmflow.task_store import TaskError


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

    def scan(self):
        board = self.verify()
        items = {}
        seen = set()
        after = None
        while True:
            project = self._verify_page(self._call(_ITEMS, {
                "owner": self._config.login, "number": self._config.number, "after": after,
            }))
            page, after = _connection(project.get("items"))
            for row in page:
                item = self._parse_item(row, board)
                if item.archived or item.id in items:
                    raise ReadError("Unexpected portfolio item")
                record = {"content_id": item.content_id, "values": {}}
                items[item.id] = record
                if item.url:
                    if _issue_parts(item.url)[0] != self._config.login.casefold():
                        record["excluded"] = True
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
                if values.get("state") == "En revisión" and values.get("evidence"):
                    record["pull_state"] = self._pull_state(values["evidence"])
            if after is None:
                return {"number": self._config.number, "items": items}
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


def reconcile(*, dry_run=False, accept_fields=None):
    boards = _destinations()
    login = boards[0]._config.login
    root = data_dir()
    path = root / "portfolio.json"
    snapshot = {"version": 1, "login": login, "boards": {}}
    findings = []
    count = 0
    today = datetime.now().astimezone().date()
    flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(root / "portfolio.lock", flags, 0o600), "a") as lock:
        if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
            raise ValueError("Untrusted portfolio lock")
        state.flock_exclusive(lock.fileno(), 0, "portfolio")
        old = {}
        try:
            info = path.lstat()
        except FileNotFoundError:
            previous = {}
        else:
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError("Untrusted portfolio snapshot")
            old = state.read_json(path)
            if old["version"] != 1 or old["login"] != login:
                raise ValueError("Portfolio account changed")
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


def dispatch(args):
    try:
        result = reconcile(dry_run=args.dry_run, accept_fields=args.accept_fields)
    except (ConfigurationError, TaskError):
        result = {"ok": False, "error": "portfolio_configuration"}
    except (ReadError, KeyError, TypeError, ValueError, OSError, RuntimeError, AttributeError, state.LockBusy):
        result = {"ok": False, "error": "portfolio_unavailable"}
    print(json.dumps(result, ensure_ascii=False, indent=None if args.json_output else 2))
    if not result["ok"]:
        raise SystemExit(1)
