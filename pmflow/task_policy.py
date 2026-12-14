"""Authorization and outbound field checks for the personal task pilot."""

import hashlib
import json
import os
import re
import stat
import subprocess
import tomllib
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import NamedTuple
from urllib.parse import urlsplit

from pmflow.gitutil import read_common_dir, remote_key
from pmflow.task_store import QueueOrigin, TaskError

HOOK_CLIENTS = (
    "codex", "claude", "opencode", "agy", "gemini", "cursor", "omp", "pi", "copilot", "amp", "qwen", "grok",
)
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
REPO_KEY = re.compile(r"github\.com/[A-Za-z0-9-]+/[A-Za-z0-9._-]+")
ISSUE_PATH = re.compile(r"/issues/[1-9][0-9]*")
# Let re compile and cache outbound checks only when a task field needs validation.
URL = r"(?i)[a-z][a-z0-9+.-]*://[^\s<>`\[\]()\"']+"
ABSOLUTE_PATH = r"(?<![\w/])(?:~?/+[\w.-]|[A-Za-z]:[\\/]|\\\\[^\s\\])"
CREDENTIAL = (
    r"(?i)\b(?:gh[pousr]_[a-z0-9]{10,}|github_pat_[a-z0-9_]{10,}|"
    r"AKIA[A-Z0-9]{16}|bearer\s+[a-z0-9_.+/=-]{8,}|"
    r"(?:password|api[_ -]?key|token|secret)[\"']?\s*[:=]\s*[\"']?[^\s\"']{6,})"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)
TEXT_FIELDS = ("title", "next_step", "blocker", "unblock", "pause_reason", "evidence")
PROJECT_KEY = re.compile(rf"{IDENTIFIER.pattern}(?:/{IDENTIFIER.pattern})*")


def _config_path() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    if not base.is_absolute():
        raise TaskError("policy_config", "XDG_CONFIG_HOME must be absolute.")
    return base / "pm-flow" / "tasks.toml"


def _path_value(value: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError("Path is relative")
    return path.resolve(strict=True)


def _paths(values: list[str]) -> tuple[Path, ...]:
    if not isinstance(values, list):
        raise TypeError("Expected a list of paths")
    result = tuple(_path_value(value) for value in values)
    if any(not path.is_dir() or path == Path(path.anchor) for path in result):
        raise ValueError("Expected a directory below the filesystem root")
    return result


def _url_parts(value: str):
    if any(char.isspace() or ord(char) < 32 for char in value) or "%" in value:
        raise ValueError("Invalid URL characters")
    parts = urlsplit(value)
    if (parts.scheme != "https" or not parts.hostname or parts.netloc != parts.hostname
            or parts.query or parts.fragment or "\\" in parts.path
            or any(piece in (".", "..") for piece in parts.path.split("/"))):
        raise ValueError("Expected an HTTPS URL without credentials, query parameters or fragment")
    return parts


def _read_config(path: Path) -> dict:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        parent = path.parent.stat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or parent.st_uid != os.getuid() or (info.st_mode | parent.st_mode) & 0o022
                or info.st_size > 65536):
            raise ValueError("Task configuration is not owner-controlled")
        return tomllib.load(file)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", LC_ALL="C")
    # Allow for scheduling delays while keeping each of the hook's Git checks below one second.
    try:
        return subprocess.run(
            ["git", "-c", "safe.bareRepository=explicit", "-C", str(cwd), *args],
            capture_output=True, text=True, timeout=0.60, env=env, check=False,
        )
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        raise TaskError("unknown_context", "Could not verify Git repository identity.") from None


def _worktree(path: Path) -> tuple[Path, Path] | None:
    answer = _git(path, "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir")
    if answer.returncode == 0:
        try:
            root, common = [_path_value(line) for line in answer.stdout.splitlines()]
            if path.is_relative_to(root):
                return root, common
        except (OSError, ValueError):
            pass
    if "not a git repository" in answer.stderr:
        return None
    raise TaskError("unknown_context", "Could not verify Git worktree.")


def _plain_descendant(directory: Path, top: Path) -> bool:
    """Reuse Git discovery only along an unbroken path to this invocation's verified root."""
    if not directory.is_relative_to(top):
        return False
    device = top.stat().st_dev
    while directory != top:
        if directory.name == ".git" or directory.stat().st_dev != device:
            return False
        for marker in (".git", "HEAD"):
            try:
                (directory / marker).lstat()
            except FileNotFoundError:
                continue
            return False
        directory = directory.parent
    return True


def _directory_identity(path: Path) -> str:
    info = path.stat()
    return f"{info.st_dev}:{info.st_ino}"


# Keep dataclass generation and its inspect dependency off the edit hook's cold path.
class TaskContext(NamedTuple):
    profile: str
    destination: str
    scope: str
    context_id: str
    cwd: Path
    repo_root: Path | None
    category: str | None
    origin: QueueOrigin

    def store_args(self) -> dict[str, str]:
        return {"profile": self.profile, "destination": self.destination, "scope": self.scope,
                "context_id": self.context_id}


class TrackingDestination(NamedTuple):
    id: str
    profile: str
    provider: str
    version: int
    account: str | None
    target: str | None
    board_url: str | None
    options: dict | None
    seal: str | None = None
    configuration_fingerprint: str | None = None


def _tracking_destinations(conf: dict, default: str) -> tuple[dict[str, TrackingDestination], dict[str, str]]:
    entries = conf.get("destinations", [])
    projects = conf.get("project_destinations", {})
    if not isinstance(entries, list) or not isinstance(projects, dict):
        raise TypeError("Invalid project routing")
    routes = {}
    identities = set()
    if isinstance(legacy := conf.get("github"), dict):
        identities.add(("personal", "github-projects", str(legacy.get("login")).casefold(),
                        str(legacy.get("project_id"))))
    for entry in entries:
        if not isinstance(entry, dict):
            raise TypeError("Invalid destination")
        if set(entry) - {"id", "profile", "provider", "version", "account", "target", "board_url", "options"}:
            raise ValueError("Unknown destination setting")
        key, profile, provider, account, target = (entry[name] for name in (
            "id", "profile", "provider", "account", "target",
        ))
        version, url, options = entry["version"], entry.get("board_url"), entry.get("options", {})
        if (not all(IDENTIFIER.fullmatch(value) for value in (key, provider))
                or not all(isinstance(value, str) and re.fullmatch(r"[!-~]{1,512}", value)
                           for value in (account, target))
                or profile != "personal" or type(version) is not int or version < 1
                or not isinstance(options, dict) or key in routes):
            raise ValueError("Invalid destination")
        if url is not None:
            _url_parts(url)
        if key == default and ("github" in conf or "board_url" in conf):
            raise ValueError("Conflicting definitions of the default destination")
        identity = (profile, provider, account.casefold(), target)
        if identity in identities:
            raise ValueError("Duplicate provider account and target")
        identities.add(identity)
        seal = hashlib.sha256(json.dumps((key, profile, provider, version, account, target)).encode()).hexdigest()
        configuration = hashlib.sha256(json.dumps(entry, sort_keys=True, allow_nan=False).encode()).hexdigest()
        routes[key] = TrackingDestination(key, profile, provider, version, account, target, url, options,
                                          seal, configuration)
    allowed = {*routes, default}
    if any(not PROJECT_KEY.fullmatch(project) or route not in allowed
           for project, route in projects.items()):
        raise ValueError("Unknown project destination")
    return routes, projects


class TaskPolicy(NamedTuple):
    destination: str
    personal_roots: tuple[Path, ...]
    excluded_roots: tuple[Path, ...]
    categories: frozenset[str]
    repositories: dict[Path, str]
    allowed_links: tuple[str, ...]
    board_url: str | None
    fingerprint: str
    github: dict | None = None
    tracking_destinations: Mapping[str, TrackingDestination] | None = None
    project_destinations: Mapping[str, str] | None = None
    context_fingerprint: str | None = None

    @classmethod
    def load(cls, path: Path | None = None) -> "TaskPolicy":
        try:
            conf = _read_config(path if path is not None else _config_path())
            destination = conf["destination"]
            if not IDENTIFIER.fullmatch(destination):
                raise ValueError("Invalid destination")
            personal_roots = _paths(conf.get("personal_roots", []))
            excluded_roots = _paths(conf.get("excluded_roots", []))
            categories = conf.get("categories", [])
            if not isinstance(categories, list) or any(not IDENTIFIER.fullmatch(value) for value in categories):
                raise ValueError("Invalid category")
            repositories = {}
            for item in conf.get("repositories", []):
                root = _path_value(item["root"])
                expected = item["remote"]
                key = remote_key(expected) or expected
                if not REPO_KEY.fullmatch(key) or not (root / ".git").exists() or root in repositories:
                    raise ValueError("Invalid repository")
                repositories[root] = key.casefold()
            links = conf.get("allowed_links", [])
            if not isinstance(links, list):
                raise TypeError("Invalid link list")
            for link in links:
                _url_parts(link)
            board = conf.get("board_url")
            if board is not None and (
                _url_parts(board).hostname != "github.com"
                or not re.fullmatch(r"/(?:users|orgs)/[A-Za-z0-9-]+/projects/[1-9][0-9]*", _url_parts(board).path)
            ):
                raise ValueError("Invalid board URL")
            # The provider parses this section separately. Its authorization and field
            # mapping still belong to the configuration the operator captured against.
            github = json.dumps(conf.get("github"), sort_keys=True, default=str)
            routes, projects = _tracking_destinations(conf, destination)
        except FileNotFoundError:
            raise TaskError("policy_missing", "Configure owner-controlled pm-flow/tasks.toml to enable tasks.") from None
        except (OSError, KeyError, AttributeError, TypeError, ValueError):
            raise TaskError("policy_config", "Invalid or untrusted task policy configuration.") from None
        context = (destination, personal_roots, excluded_roots, sorted(categories),
                   sorted(repositories.items()), tuple(links))
        fingerprint = hashlib.sha256(repr((*context, board, github)).encode()).hexdigest()
        context_fingerprint = hashlib.sha256(repr(context).encode()).hexdigest()
        return cls(destination, personal_roots, excluded_roots, frozenset(categories),
                   repositories, tuple(links), board, fingerprint, conf.get("github"),
                   MappingProxyType(routes), MappingProxyType(projects), context_fingerprint)

    def tracking_destination(self, destination: str) -> TrackingDestination:
        route = (self.tracking_destinations or {}).get(destination)
        if route is not None:
            return route
        if destination == self.destination:
            return TrackingDestination(destination, "personal", "github-projects", 1, None, None,
                                       self.board_url, self.github)
        raise TaskError("queued_context_revoked", "The tracking destination is no longer authorized.")

    def board_url_for(self, destination: str) -> str | None:
        route = self.tracking_destination(destination)
        if route.board_url is not None:
            return route.board_url
        if route.seal is None and destination == self.destination:
            return self.board_url
        return None

    def destination_for(self, project: str | None) -> str:
        return (self.project_destinations or {}).get(project, self.destination)

    def fingerprint_for(self, route: TrackingDestination) -> str:
        if route.seal is None:
            return self.fingerprint
        return hashlib.sha256(f"{self.context_fingerprint}:{route.configuration_fingerprint}".encode()).hexdigest()

    def _allowed_worktree(self, top: Path, common: Path) -> None:
        allowed = {expected for root, expected in self.repositories.items()
                   if read_common_dir(str(root)) == str(common)}
        if len(allowed) != 1:
            raise TaskError("excluded_context", "Repository identity is not authorized.")
        stored = _git(top, "config", "--get-all", "remote.origin.url")
        effective = _git(top, "remote", "get-url", "--all", "origin")
        for result in (stored, effective):
            values = result.stdout.splitlines()
            key = remote_key(values[0]) if len(values) == 1 else None
            if result.returncode or not key or key.casefold() not in allowed:
                raise TaskError("excluded_context", "Repository remote does not match the policy.")
        if (
            top in self.repositories and common == top / ".git"
            and stat.S_ISDIR(common.lstat().st_mode)
            and not any(os.path.lexists(common / marker) for marker in ("commondir", "gitdir"))
        ):
            # Git already verified the explicitly configured main checkout and its physical admin directory.
            return
        registered = _git(top, "worktree", "list", "--porcelain", "-z")
        if registered.returncode or f"worktree {top}" not in registered.stdout.split("\0"):
            raise TaskError("excluded_context", "Worktree is not registered for the allowed repository.")

    def context(
        self, cwd: str | Path, *, category: str | None = None, targets: tuple[str | Path, ...] = (),
        project: str | None = None,
    ) -> TaskContext:
        route = self.tracking_destination(self.destination_for(project if project is not None else category))
        fingerprint = self.fingerprint_for(route)
        try:
            launch = Path(cwd).resolve(strict=True)
            if not Path(cwd).is_absolute() or not launch.is_dir() or any(not str(target) for target in targets):
                raise ValueError("Invalid target")
            physical = [launch, *((launch / target).resolve(strict=False) for target in targets)]
            if any(path.is_relative_to(root) for path in physical for root in self.excluded_roots):
                raise TaskError("excluded_context", "An effective path is excluded by the policy.")
            worktree = _worktree(launch)
            origins = {launch}
            for path in physical[1:]:
                directory = next(parent for parent in (path, *path.parents) if parent.is_dir())
                if directory in origins:
                    continue
                origins.add(directory)
                if worktree and _plain_descendant(directory, worktree[0]):
                    continue
                if _worktree(directory) != worktree:
                    raise TaskError("excluded_context", "The launch and target paths have different contexts.")
            if worktree:
                if category:
                    raise TaskError("category_in_repo", "Use the repository context for tasks in a worktree.")
                top, common = worktree
                if any(os.path.lexists(parent / ".git") for directory in origins
                       for parent in (directory, *directory.parents)
                       if parent != top and parent.is_relative_to(top)):
                    raise TaskError("unknown_context", "An effective path has an unresolved Git worktree.")
                self._allowed_worktree(top, common)
                scope = f"repo:{common}"
                context_id = f"{fingerprint}:{top}:{_directory_identity(top)}:{_directory_identity(common)}"
            else:
                if not category or category not in self.categories:
                    raise TaskError("category_required", "A task without a repo requires an explicit personal category.")
                roots = [root for root in self.personal_roots if all(path.is_relative_to(root) for path in physical)]
                if not roots:
                    raise TaskError("excluded_context", "The launch and target paths are outside the personal roots.")
                root = max(roots, key=lambda root: len(root.parts))
                if any(os.path.lexists(parent / ".git") for directory in origins
                       for parent in (directory, *directory.parents) if parent.is_relative_to(root)):
                    raise TaskError("unknown_context", "An effective path has an unresolved Git worktree.")
                top = None
                scope = f"category:{category}"
                context_id = f"{fingerprint}:{scope}:{root}:{_directory_identity(root)}"
            if route.seal is not None:
                context_id += f":route:{route.seal}"
            origin = QueueOrigin(str(launch), category, _directory_identity(launch), fingerprint)
        except (OSError, StopIteration, ValueError, RuntimeError):
            raise TaskError("unknown_context", "Could not determine the effective task context.") from None
        return TaskContext(route.profile, route.id, scope, context_id, launch, top, category, origin)

    def authorize_queued_task(self, operation: dict[str, object]) -> TaskContext:
        """Re-resolve local outbox provenance under a freshly loaded policy before dispatch."""
        cwd = operation.get("origin_cwd")
        category = operation.get("origin_category")
        project = operation.get("project")
        if (not isinstance(cwd, str) or (category is not None and not isinstance(category, str))
                or (project is not None and not isinstance(project, str))):
            raise TaskError("queued_context_revoked", "Queued task provenance is missing or its policy changed.")
        route = self.tracking_destination(self.destination_for(project if project is not None else category))
        if operation.get("policy_fingerprint") != self.fingerprint_for(route):
            raise TaskError("queued_context_revoked", "Queued task provenance is missing or its policy changed.")
        try:
            current = self.context(cwd, category=category, project=project)
        except TaskError:
            raise TaskError("queued_context_revoked", "The queued task context is no longer authorized.") from None
        expected = {
            **current.store_args(), "origin_cwd": current.origin.cwd,
            "origin_category": current.origin.category, "origin_identity": current.origin.directory_identity,
        }
        if any(operation.get(key) != value for key, value in expected.items()):
            raise TaskError("queued_context_revoked", "The physical queued task context changed.")
        return current

    def _github_repo(self, value: str) -> tuple[str, str] | None:
        parts = _url_parts(value)
        if parts.hostname != "github.com":
            return None
        segments = parts.path.split("/")
        if len(segments) < 3:
            return None
        repo = "github.com/" + "/".join(segments[1:3])
        if repo.casefold() not in self.repositories.values():
            return None
        return repo.casefold(), "/" + "/".join(segments[3:])

    def issue_url(self, value: str, context: TaskContext | None = None) -> str:
        try:
            result = self._github_repo(value)
            if result and ISSUE_PATH.fullmatch(result[1]):
                if context and context.repo_root:
                    common = context.scope.removeprefix("repo:")
                    if not any(expected == result[0] and read_common_dir(str(root)) == common
                               for root, expected in self.repositories.items()):
                        raise ValueError("Issue from another repository")
                return f"https://{result[0]}{result[1]}"
        except ValueError:
            pass
        raise TaskError("unsafe_link", "Use an issue URL from the authorized repository.")

    def text(self, field: str, value: str) -> str:
        import unicodedata

        value = value.strip()
        max_size = 160 if field == "title" else 1024
        if (not value or len(value) > max_size
                or any(unicodedata.category(char).startswith("C") and char not in "\n\t" for char in value)
                or re.search(CREDENTIAL, value)):
            raise TaskError("unsafe_content", f"Invalid or sensitive content for field {field}.")

        def replace_link(match: re.Match[str]) -> str:
            link = match.group().rstrip(".,")
            try:
                _url_parts(link)
                if self._github_repo(link) or any(
                    link == allowed or link.startswith(allowed.rstrip("/") + "/")
                    for allowed in self.allowed_links
                ):
                    return "link"
            except ValueError:
                pass
            raise TaskError("unsafe_link", "A task contains a URL outside the explicit allowlist.")

        if re.search(ABSOLUTE_PATH, re.sub(URL, replace_link, value)):
            raise TaskError("unsafe_content", f"Local paths are excluded from field {field}.")
        return value

    def validate_snapshot(self, payload: dict) -> None:
        """Recheck the queue's outbound text and issue URL under the current policy."""
        for field in TEXT_FIELDS:
            value = payload.get(field)
            if value or (value is not None and not isinstance(value, str)):
                if not isinstance(value, str):
                    raise TaskError("unsafe_content", "Task payload fields must be text.")
                self.text(field, value)
        if payload.get("issue_url"):
            if not isinstance(payload["issue_url"], str):
                raise TaskError("unsafe_link", "Task issue URL must be text.")
            self.issue_url(payload["issue_url"])
