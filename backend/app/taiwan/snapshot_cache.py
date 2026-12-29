"""Process-local reuse of expensive read-only page snapshots, keyed by their stored inputs."""
from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable, Hashable, Iterable
from pathlib import Path
from typing import Generic, TypeVar

T = TypeVar("T")


def input_generation(paths: Iterable[Path]) -> tuple[Hashable, ...]:
    """Identity of every file behind a snapshot; it changes whenever one is written."""
    from app.taiwan.beginner_selection import _path_generation

    return tuple(_path_generation(path) for path in paths)


class SnapshotCache(Generic[T]):
    """Keep the latest few results; concurrent requests wait for one computation.

    ``key`` runs under the lock and before ``compute``, so a write during the
    computation makes the next request recompute. Callers must not mutate results.
    """

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._lock = threading.Lock()
        self._items: OrderedDict[Hashable, T] = OrderedDict()

    def get(self, key: Callable[[], Hashable], compute: Callable[[], T]) -> T:
        with self._lock:
            identity = key()
            if identity not in self._items:
                self._items[identity] = compute()
                while len(self._items) > self._limit:
                    self._items.popitem(last=False)
            self._items.move_to_end(identity)
            return self._items[identity]

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
