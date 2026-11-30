"""The one place git is run from hooks: short timeout, no prompts, no index lock."""

import os
import re
import subprocess
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

NETWORK_SCHEMES = {"https", "http", "ssh", "git", "git+ssh"}
# `[user@]host:path`; a slash before the colon makes it a local path, `::` a remote helper.
SCP_LIKE = re.compile(r"([^/:]+@)?(\[[^/\]]+\]|[^/:@\[\]]+):(?!:)(.*)")


def git(cwd: str, *args: str) -> str | None:
    """Stripped stdout of `git -C cwd ...`, or None on failure, timeout or empty output."""
    try:
        p = subprocess.run(
            ["git", "-C", cwd, *args], capture_output=True, text=True, errors="replace", timeout=1,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    out = p.stdout.strip()
    return out if p.returncode == 0 and out else None


def common_dir(path: str) -> str | None:
    """Realpath of the git directory shared by the repo of `path` and all its worktrees."""
    if not os.path.isdir(path):
        return None
    out = git(path, "rev-parse", "--git-common-dir")
    return os.path.realpath(os.path.join(path, out)) if out else None


def _first_bytes(path) -> str:
    with open(path, "rb") as f:
        return os.fsdecode(f.read(4096)).rstrip("\r\n")


def read_common_dir(path: str) -> str | None:
    """`common_dir` read from git's on-disk layout, for paths checked in bulk: a process each
    would break the hook budget. What it cannot read is None, never an enclosing repo, so
    comparing it with git's own answer can miss but not match the wrong repo."""
    if not os.path.isdir(path):
        return None
    here = Path(os.path.realpath(path))
    try:
        device = os.stat(here).st_dev
        for d in (here, *here.parents):
            if os.stat(d).st_dev != device:  # git does not search across filesystems either
                return None
            dot = d / ".git"
            if dot.is_dir():
                git_dir = dot
            elif os.path.lexists(dot):
                line = _first_bytes(dot) if dot.is_file() else ""
                if not line.startswith("gitdir: "):
                    return None
                git_dir = d / line.removeprefix("gitdir: ")
            elif os.path.lexists(d / "HEAD") and (d / "objects").is_dir() and (d / "refs").is_dir():
                git_dir = d  # a bare repo, or inside a .git directory
            else:
                continue
            git_dir = os.path.realpath(git_dir)
            if not os.path.lexists(os.path.join(git_dir, "HEAD")):
                return None  # not a git directory, such as an empty `.git`
            pointer = os.path.join(git_dir, "commondir")
            if os.path.isfile(pointer):  # a linked worktree's own git directory
                git_dir = os.path.realpath(os.path.join(git_dir, _first_bytes(pointer)))
            return git_dir if os.path.isdir(git_dir) else None
    except (OSError, ValueError):
        return None
    return None


def checkout_root(path: str) -> str | None:
    """The main checkout of the work tree holding `path` (removing a linked worktree does not
    remove it); the work tree itself when the git directory lives elsewhere."""
    top = git(path, "rev-parse", "--show-toplevel") if os.path.isdir(path) else None
    if not top:
        return None
    common = common_dir(path)
    return os.path.dirname(common) if common and os.path.basename(common) == ".git" else top


def remote_key(url) -> str | None:
    """`host/path` of a network remote URL, the same for every transport; None when it names no host."""
    if not isinstance(url, str):
        return None
    url = url.strip()
    if "://" in url:
        try:
            parts = urlsplit(url)
            parts.port  # raises on a port that is not a number
        except ValueError:
            return None
        if parts.scheme not in NETWORK_SCHEMES:
            return None
        host, path = parts.hostname, parts.path
    else:
        m = SCP_LIKE.fullmatch(url)
        if not m:
            return None
        host, path = m.group(2).strip("[]").lower(), re.split(r"[?#]", m.group(3))[0]
    segments = path.strip("/").removesuffix(".git").rstrip("/").split("/")
    if not host or not segments[-1]:
        return None
    return "/".join([host, *(s.lower() for s in segments[:-1]), segments[-1]])


def public_url(url: str) -> str | None:
    """`url` without credentials, query or fragment; None unless it is a network URL.

    An `@` past the host means an unencoded password was split apart, so nothing is safe to keep.
    """
    url = url.strip()
    if remote_key(url) is None:
        return None
    if "://" not in url:
        return None if "@" in SCP_LIKE.fullmatch(url).group(3) else re.split(r"[?#]", url)[0]
    parts = urlsplit(url)
    if "@" in parts.path + parts.query + parts.fragment:
        return None
    userinfo, _, host = parts.netloc.rpartition("@")
    user = userinfo.partition(":")[0]
    if user and parts.scheme not in ("http", "https"):
        host = f"{user}@{host}"
    return urlunsplit((parts.scheme, host, parts.path, "", ""))


def remote_keys(path: str) -> set[str]:
    """Keys of every remote of the repo at `path`, as stored and as `insteadOf` rewrites them."""
    stored = git(path, "config", "--get-regexp", r"^remote\..*\.url$") or ""
    urls = [line.partition(" ")[2] for line in stored.splitlines()]
    rewritten = git(path, "remote", "-v") or ""  # `name<TAB>url (fetch)`
    urls += [line.partition("\t")[2].rsplit(" (", 1)[0] for line in rewritten.splitlines()]
    return {key for key in map(remote_key, urls) if key}
