"""Where plugin state and the project roots live."""

import hashlib
import os
from pathlib import Path

# Folders inside a project root that are never projects.
SKIP_DIRS = {"meta", "learnings", "sessions", "decisions", "tools", "test", ".obsidian",
             "oncall", "_templates"}


def data_dir() -> Path:
    env = os.environ.get("PM_FLOW_DATA")
    if env:
        path = Path(env)
    else:
        xdg = os.environ.get("XDG_STATE_HOME")
        base = Path(xdg) if xdg else Path.home() / ".local" / "state"
        path = base / "pm-flow"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)  # claims name paths and session ids: owner only, even if it pre-existed
    return path


def project_key(project_dir) -> str:
    """Name plus a hash of the full path: the same folder name can exist under two project roots."""
    real = os.path.realpath(project_dir)
    return f"{Path(real).name}-{hashlib.sha1(real.encode()).hexdigest()[:10]}"


def projects_roots() -> list[Path]:
    env = os.environ.get("PM_PROJECTS_ROOTS")
    if env:
        return [Path(p).expanduser() for p in env.split(os.pathsep) if p]
    return [Path.home() / "projects", Path.home() / "projects-work"]
