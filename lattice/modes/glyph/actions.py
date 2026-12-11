"""Actions and menus of the Lattice Glyph shell, from the shared table.

The table, the mode group, the toolbar grouping and the drag-and-drop helpers live in
``lattice.ui.actions``. Glyph contributes its own second-group action: exporting the
text, which Glitch does not have.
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
    from lattice.modes.glyph.window import MainWindow

EXTRA_KEY = "export_text"


def _extra(window: MainWindow) -> tuple[str, str, Callable[..., None], QKeySequence | None]:
    """Return Glyph's own action: export the rendered text."""
    return (EXTRA_KEY, tr("Export text…"), window.export_text, None)


def build_actions(window: MainWindow) -> dict[str, QAction]:
    """Create every action of the shell, Glyph's text export included."""
    return _build_actions(window, _extra(window))


def build_menus(window, actions: dict[str, QAction]) -> None:
    """Create File, Edit and View, with Glyph's own action in its menu."""
    _build_menus(window, actions, file_extra=EXTRA_KEY)


__all__ = [
    "EXTRA_KEY", "IMAGE_SUFFIXES", "MODES", "add_action", "build_actions", "build_menus",
    "connect_shutdown", "dropped_images",
    "handle_drag_enter", "handle_drop",
]
