"""The one place git is run from hooks: short timeout, no prompts, no index lock."""

import os
import re
import subprocess
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

NETWORK_SCHEMES = {"https", "http", "ssh", "git", "git+ssh"}
# `[user@]host:path`; a slash before the colon makes it a local path, `::` a remote helper.
SCP_LIKE = re.compile(r"([^/:]+@)?(\[[^/\]]+\]|[^/:@\[\]]+):(?!:)(.*)")


def run_git(cwd: str, *args: str) -> subprocess.CompletedProcess | None:
    """The finished `git -C cwd ...`; None when it times out or cannot run."""
    try:
        return subprocess.run(
            # A cloned tree can carry the files of a bare repository: never take one found by search.
            ["git", "-c", "safe.bareRepository=explicit", "-C", cwd, *args],
            capture_output=True, text=True, errors="replace", timeout=1,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _output(cwd: str, *args: str, ok=(0,)) -> str | None:
    """Stripped stdout, possibly empty, of a git call that exits with a code in `ok`; else None."""
    p = run_git(cwd, *args)
    return p.stdout.strip() if p and p.returncode in ok else None


def git(cwd: str, *args: str) -> str | None:
    """Stripped stdout of `git -C cwd ...`, or None on failure, timeout or empty output."""
    return _output(cwd, *args) or None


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
    """What to record for the repo of the work tree holding `path`: a path that removing a linked
    worktree leaves in place. That is the main checkout, or the common git directory when it is not
    named `.git` (a bare repo or a separate git directory); outside a linked worktree, the work
    tree itself."""
    top = git(path, "rev-parse", "--show-toplevel") if os.path.isdir(path) else None
    if not top:
        return None
    common, own = common_dir(path), git(path, "rev-parse", "--git-dir")
    if not common or not own or os.path.realpath(os.path.join(path, own)) == common:
        return top
    return os.path.dirname(common) if os.path.basename(common) == ".git" else common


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
    """`url` without credentials, query or fragment; None unless it is a network URL. The only
    user kept is the conventional `git` of SSH forms.

    An `@` past the host means an unencoded password was split apart, so nothing is safe to keep;
    nor is a path with `;`, which can introduce parameters.
    """
    url = url.strip()
    if remote_key(url) is None:
        return None
    if "://" not in url:
        user, path = SCP_LIKE.fullmatch(url).group(1, 3)
        if "@" in path or ";" in path:
            return None
        rest = re.split(r"[?#]", url.removeprefix(user or ""))[0]  # a user may hold `?` or `#`
        return f"git@{rest}" if user == "git@" else rest
    parts = urlsplit(url)
    if "@" in parts.path + parts.query + parts.fragment or ";" in parts.path:
        return None
    userinfo, _, host = parts.netloc.rpartition("@")
    if userinfo.partition(":")[0] == "git" and parts.scheme in ("ssh", "git+ssh"):
        host = f"git@{host}"
    return urlunsplit((parts.scheme, host, parts.path, "", ""))


def remote_keys(path: str) -> set[str] | None:
    """Keys of every remote of the repo at `path`, as stored and as `insteadOf` rewrites them;
    None when git could not list them."""
    stored = _output(path, "config", "--get-regexp", r"^remote\..*\.(push)?url$", ok=(0, 1))  # 1: no match
    rewritten = _output(path, "remote", "-v")  # `name<TAB>url (fetch)`
    if stored is None or rewritten is None:
        return None
    urls = [line.partition(" ")[2] for line in stored.splitlines()]
    urls += [line.partition("\t")[2].rsplit(" (", 1)[0] for line in rewritten.splitlines()]
    return {key for key in map(remote_key, urls) if key}
