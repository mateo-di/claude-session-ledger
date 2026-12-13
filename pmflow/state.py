"""Locked, atomic access to <project>/.pm-state.json.

Every write goes through here so concurrent writers never lose an update and
readers never see a truncated file.
"""

import fcntl
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

STATE_NAME = ".pm-state.json"


LOCK_TIMEOUT = 5.0  # a stuck holder must fail a hook, not hang it (and the global lock with it)


class LockBusy(Exception):
    """A lock stayed held past its timeout."""


class Skip(Exception):
    """Raise inside `update` to leave the file untouched and exit the block."""


def read_json(path: Path) -> dict:
    with open(path) as f:
        return json.load(f)


def read_dict(path: Path) -> dict | None:
    """The JSON object in `path`, or None when it is missing, unreadable or not an object."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_json(path: Path, data: dict) -> None:
    """Atomic replace; same formatting the original writer produced."""
    write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def write_text(path: Path, text: str) -> None:
    """Write a temp file in the same directory, fsync, then os.replace: readers never see a partial file."""
    path = Path(path).absolute()
    # Keep tempfile and shutil off the hook startup path. Only clean up a name we created.
    for _ in range(8):
        tmp = path.parent / f".pm-{os.urandom(16).hex()}.tmp"
        if tmp == path:
            continue
        try:
            fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            continue
        break
    else:
        raise FileExistsError("Could not reserve a temporary state file")
    try:
        try:
            with os.fdopen(fd, "w", closefd=False) as f:
                f.write(text)
                f.flush()
                os.fsync(fd)
            if path.exists():
                os.fchmod(fd, path.stat().st_mode & 0o7777)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def flock_exclusive(fd: int, timeout: float, what: str) -> None:
    """Take an exclusive flock on fd, raising LockBusy if `what` stays held past `timeout`."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise LockBusy(f"{what} busy for {timeout}s") from None
            time.sleep(0.01)


@contextmanager
def lock(project_dir: Path):
    # Lock the directory itself: no lock file to litter project folders, and
    # os.replace of the state file does not affect a lock held on the directory.
    fd = os.open(project_dir, os.O_RDONLY)
    try:
        flock_exclusive(fd, LOCK_TIMEOUT, f"{project_dir} state lock")
        yield
    finally:
        os.close(fd)  # closing releases the flock


@contextmanager
def update(project_dir: Path):
    """Read-modify-write under an exclusive lock; the block mutates `data`.

    Nothing is written when the block raises (including SystemExit) or raises Skip.
    """
    project_dir = Path(project_dir)
    pm_path = project_dir / STATE_NAME
    with lock(project_dir):
        data = read_json(pm_path)
        try:
            yield data
        except Skip:
            return
        write_json(pm_path, data)
