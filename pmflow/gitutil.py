"""The one place git is run from hooks: short timeout, no prompts, no index lock."""

import os
import subprocess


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
