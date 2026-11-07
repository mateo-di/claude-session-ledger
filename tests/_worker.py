"""Subprocess worker: N locked read-modify-write increments of stats.counter."""

import sys
from pathlib import Path

root, project, n = sys.argv[1], sys.argv[2], int(sys.argv[3])
sys.path.insert(0, root)

from pmflow import state  # noqa: E402

for _ in range(n):
    with state.update(Path(project)) as data:
        stats = data.setdefault("stats", {})
        stats["counter"] = stats.get("counter", 0) + 1
