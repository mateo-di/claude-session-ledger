"""Where plugin state and the project roots live, and the plugin options that move them."""

import hashlib
import json
import os
from pathlib import Path

# Folders inside a project root that are never projects.
SKIP_DIRS = {"meta", "learnings", "sessions", "decisions", "tools", "test", ".obsidian",
             "oncall", "_templates"}

DEFAULT_BM_PROJECTS = "personal=main,work=main"
OPTION_KEYS = ("projects_roots", "bm_projects")  # the plugin options pm reads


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


def _saved_options() -> tuple[dict, str | None]:
    """(this plugin's options saved in Claude Code's settings.json, why the file was ignored).
    The file can hold secrets: the reason never quotes it."""
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    path = (Path(base) if base else Path.home() / ".claude") / "settings.json"
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, NotADirectoryError):
        return {}, None
    except (OSError, ValueError, RecursionError):
        return {}, f"{path} ignored: unreadable or not valid JSON"
    wrong_shape = f"{path} ignored: unexpected shape of pluginConfigs"
    configs = settings.get("pluginConfigs", {}) if isinstance(settings, dict) else None
    if not isinstance(configs, dict):
        return {}, wrong_shape
    entries = [v for k, v in configs.items() if k.startswith("pm-flow@")]
    if len(entries) > 1:
        return {}, f"{path} ignored: more than one pm-flow@<marketplace> entry in pluginConfigs"
    entry = entries[0] if entries else {}
    options = entry.get("options", {}) if isinstance(entry, dict) else None
    if not isinstance(options, dict) or not all(
        isinstance(v, str) or (isinstance(v, list) and all(isinstance(i, str) for i in v))
        for v in (options.get(key, "") for key in OPTION_KEYS)
    ):
        return {}, wrong_shape
    return options, None


def _plugin_values(key: str):
    """The option as the plugin has it, best source first: the variable Claude Code sets for
    hook processes only, then the settings file, which is read only if reached."""
    yield os.environ.get(f"CLAUDE_PLUGIN_OPTION_{key.upper()}", "")
    yield _saved_options()[0].get(key, "")


def _usable_roots(value) -> list[Path]:
    """The absolute paths in a projects_roots plugin value; a relative root would depend on the cwd."""
    entries = value.split(",") if isinstance(value, str) else value
    return [Path(p) for p in (os.path.expanduser(e.strip()) for e in entries if "\0" not in e)
            if os.path.isabs(p)]


def config_warnings() -> list[str]:
    """Why the settings file, or a projects_roots plugin value that was consulted, was ignored."""
    warning = _saved_options()[1]
    warnings = [warning] if warning else []
    if not os.environ.get("PM_PROJECTS_ROOTS"):
        names = ("CLAUDE_PLUGIN_OPTION_PROJECTS_ROOTS", "the saved plugin option projects_roots")
        for name, value in zip(names, _plugin_values("projects_roots")):
            if _usable_roots(value):
                break
            if value:
                warnings.append(f"{name} ignored: no absolute path in it")
    return warnings


def projects_roots() -> list[Path]:
    env = os.environ.get("PM_PROJECTS_ROOTS")
    if env:
        return [Path(p).expanduser() for p in env.split(os.pathsep) if p]
    for value in _plugin_values("projects_roots"):
        roots = _usable_roots(value)
        if roots:
            return roots
    return [Path.home() / "projects", Path.home() / "projects-work"]


def bm_projects() -> str:
    """The `label=project,...` mapping. A set but empty PM_BM_PROJECTS maps nothing."""
    env = os.environ.get("PM_BM_PROJECTS")
    if env is not None:
        return env
    for value in _plugin_values("bm_projects"):
        text = value if isinstance(value, str) else ",".join(v for v in value if v.strip())
        if text.strip():
            return text
    return DEFAULT_BM_PROJECTS
