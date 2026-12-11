"""Actions and menus of the Lattice Glitch shell, from the shared table.

The table, the mode group, the toolbar grouping and the drag-and-drop helpers live in
``lattice.ui.actions``. Glitch contributes its own second-group action: rerolling the
seed, which Glyph does not have.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from PySide6.QtGui import QAction, QKeySequence

from lattice.i18n import tr
from lattice.ui.actions import (
    IMAGE_SUFFIXES,
    MODES,
    add_action,
    connect_shutdown,
    dropped_images,
    handle_drag_enter,
    handle_drop,
)
from lattice.ui.actions import (
    build_actions as _build_actions,
)
from lattice.ui.actions import (
    build_menus as _build_menus,
)

if TYPE_CHECKING:
    from lattice.modes.glitch.window import MainWindow

EXTRA_KEY = "reroll"


def _extra(window: MainWindow) -> tuple[str, str, Callable[..., None], QKeySequence | None]:
    """Return Glitch's own action: reroll the seed."""
    return (EXTRA_KEY, tr("Reroll seed"), window.reroll, QKeySequence("R"))


def build_actions(window: MainWindow) -> dict[str, QAction]:
    """Create every action of the shell, Glitch's reroll included."""
    return _build_actions(window, _extra(window))


def build_menus(window, actions: dict[str, QAction]) -> None:
    """Create File, Edit and View, with Glitch's own action in its menu."""
    _build_menus(window, actions, edit_extra=EXTRA_KEY)


__all__ = [
    "EXTRA_KEY", "IMAGE_SUFFIXES", "MODES",
    "add_action", "build_actions", "build_menus", "connect_shutdown",
    "dropped_images", "handle_drag_enter", "handle_drop",
]
