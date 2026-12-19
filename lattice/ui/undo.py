"""Shared bounded undo/redo stack for immutable pipeline and session snapshots."""

from __future__ import annotations

import copy
import time
from collections.abc import Callable

UNDO_DEPTH = 50
COALESCE_MS = 400


def snapshot[T](state: T) -> T:
    """Return a deep copy of state that no caller can mutate in place."""
    return copy.deepcopy(state)


class UndoStack[T]:
    """Bounded undo/redo history over immutable state snapshots."""

    def __init__(
        self,
        depth: int = UNDO_DEPTH,
        coalesce_ms: int = COALESCE_MS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Create an empty stack keeping at most depth snapshots."""
        if depth < 1:
            raise ValueError(f"depth must be >= 1, got {depth}")
        self.depth = int(depth)
        self.coalesce_ms = int(coalesce_ms)
        self._clock = clock
        self._entries: list[T] = []
        self._index = -1
        self._coalescing = False
        self._last_push = 0.0

    def reset(self, state: T) -> None:
        """Forget the whole history and start again from state."""
        self._entries = [snapshot(state)]
        self._index = 0
        self._coalescing = False

    def clear(self) -> None:
        """Remove every entry and leave the stack empty."""
        self._entries.clear()
        self._index = -1
        self._coalescing = False

    def push(self, state: T, *, coalesce: bool = False) -> None:
        """Record state as the newest entry, merging rapid bursts when coalesce is True."""
        entry = snapshot(state)
        if self._entries and self._entries[self._index] == entry:
            return
        now = self._clock()
        if self._merge(entry, coalesce, now):
            self._last_push = now
            return
        del self._entries[self._index + 1 :]
        self._entries.append(entry)
        self._index = len(self._entries) - 1
        self._trim()
        self._coalescing = coalesce
        self._last_push = now

    def undo(self) -> T | None:
        """Step back one entry and return it, or None when there is nothing to undo."""
        if not self.can_undo():
            return None
        self._index -= 1
        self._coalescing = False
        return snapshot(self._entries[self._index])

    def redo(self) -> T | None:
        """Step forward one entry and return it, or None when there is nothing to redo."""
        if not self.can_redo():
            return None
        self._index += 1
        self._coalescing = False
        return snapshot(self._entries[self._index])

    def can_undo(self) -> bool:
        """Return True when there is an older snapshot to step back to."""
        return self._index > 0

    def can_redo(self) -> bool:
        """Return True when there is a newer snapshot to step forward to."""
        return 0 <= self._index < len(self._entries) - 1

    def current(self) -> T | None:
        """Return the snapshot the stack points at, or None when it is empty."""
        if 0 <= self._index < len(self._entries):
            return snapshot(self._entries[self._index])
        return None

    def __len__(self) -> int:
        """Return the number of stored snapshots."""
        return len(self._entries)

    def _merge(self, entry: T, coalesce: bool, now: float) -> bool:
        """Replace the newest entry with entry when it belongs to the same rapid burst."""
        if not coalesce or not self._coalescing or self._index < 1:
            return False
        if self._index != len(self._entries) - 1:
            return False
        if (now - self._last_push) * 1000.0 > self.coalesce_ms:
            return False
        self._entries[self._index] = entry
        return True

    def _trim(self) -> None:
        """Drop the oldest snapshots so the stack never exceeds depth entries."""
        excess = len(self._entries) - self.depth
        if excess > 0:
            del self._entries[:excess]
            self._index -= excess


__all__ = ["COALESCE_MS", "UNDO_DEPTH", "UndoStack", "snapshot"]
