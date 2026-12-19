"""Actions and menus shared by the Glyph and Glitch shells, built from one table.

Glitch and Glyph carried near-identical copies. They differed by one action (Glitch offers
"Reroll seed" (R), Glyph offers "Export text…"), so that entry is a parameter and the rest of
the table, the mode group, the menus and the drag-and-drop helpers live here. There is no
toolbar any more: every action sits in the File, Edit or View menu, and the most used ones
also have a button in the inspector or the bottom bar (lattice.ui.inspector).
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QMimeData
from PySide6.QtGui import QAction, QActionGroup, QDragEnterEvent, QDropEvent, QKeySequence
from PySide6.QtWidgets import QApplication, QMainWindow, QMenu

from lattice.i18n import tr

if TYPE_CHECKING:
    from typing import Protocol

    class MainWindow(Protocol):
        """The window API the table relies on; both shells satisfy it."""

        canvas: object
        mode_group: object

        def open_dialog(self) -> None: ...
        def get_from_host(self) -> None: ...
        def send_to_host(self) -> None: ...
        def export_dialog(self) -> None: ...
        def open_path(self, path: Path) -> None: ...
        def set_mode(self, mode: str) -> None: ...
        def status(self, text: str) -> None: ...

MODES: tuple[tuple[str, str, str], ...] = (
    ("mode_before", "Before", "before"),
    ("mode_after", "After", "after"),
    ("mode_split", "Split", "split"),
)
IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp"})


def add_action(window: QMainWindow, key: str, text: str, slot: Callable[..., None],
               shortcut: QKeySequence | None = None) -> QAction:
    """Create one action on window, register it under key and connect it to slot."""
    action = QAction(text, window)
    action.setObjectName(key)
    if shortcut is not None:
        action.setShortcut(shortcut)
    action.triggered.connect(slot)
    window.addAction(action)
    return action


def build_actions(window: MainWindow,
                  extra: tuple[str, str, Callable[..., None], QKeySequence | None] | None = None,
                  ) -> dict[str, QAction]:
    """Create every action of the shell and return them keyed by object name.

    `extra` is the shell's own action: (key, text, slot, shortcut); build_menus places it.
    """
    std = QKeySequence.StandardKey
    actions: dict[str, QAction] = {}
    table: tuple[tuple[str, str, Callable[..., None], QKeySequence | None], ...] = (
        ("open_image", tr("Open image"), window.open_dialog, std.Open),
        ("get_from_host", tr("Get from host"), window.get_from_host, None),
        ("send_to_host", tr("Send to host"), window.send_to_host, None),
        ("export_image", tr("Export…"), window.export_dialog, std.Save),
        *((extra,) if extra is not None else ()),
        ("zoom_fit", tr("Zoom Fit"), window.canvas.zoom_fit, None),
        ("zoom_100", tr("100 %"), lambda: window.canvas.set_zoom(1.0), None),
        ("zoom_200", tr("200 %"), lambda: window.canvas.set_zoom(2.0), None),
        ("zoom_400", tr("400 %"), lambda: window.canvas.set_zoom(4.0), None),
    )
    for key, text, slot, shortcut in table:
        actions[key] = add_action(window, key, text, slot, shortcut)
    group = QActionGroup(window)
    for key, text, mode in MODES:
        action = add_action(window, key, tr(text),
                            lambda _checked=False, m=mode: window.set_mode(m))
        action.setCheckable(True)
        action.setChecked(mode == "after")
        group.addAction(action)
        actions[key] = action
    window.mode_group = group
    return actions


FILE_KEYS = ("open_image", "export_image", "@file_extra", None, "get_from_host", "send_to_host")
EDIT_KEYS = ("undo", "redo", None, "randomize", "mutate", "@edit_extra")
VIEW_KEYS = ("mode_before", "mode_after", "mode_split", "toggle_split", None,
             "zoom_fit", "zoom_100", "zoom_200", "zoom_400", None, "snapshots")


def _fill(menu: QMenu, actions: dict[str, QAction], keys: tuple, extras: dict[str, str]) -> None:
    """Add the actions named by keys to menu; None is a separator, @name an extra key."""
    for key in keys:
        if key is None:
            menu.addSeparator()
            continue
        key = extras.get(key, key)
        if key in actions:
            menu.addAction(actions[key])


def build_menus(window: QMainWindow, actions: dict[str, QAction], *,
                file_extra: str | None = None, edit_extra: str | None = None) -> None:
    """Create File, Edit and View in the window's menu bar; Lattice shows them as its own."""
    extras = {"@file_extra": file_extra or "", "@edit_extra": edit_extra or ""}
    bar = window.menuBar()
    window.file_menu = bar.addMenu(tr("File"))
    _fill(window.file_menu, actions, FILE_KEYS, extras)
    window.edit_menu = bar.addMenu(tr("Edit"))
    _fill(window.edit_menu, actions, EDIT_KEYS, extras)
    window.view_menu = bar.addMenu(tr("View"))
    _fill(window.view_menu, actions, VIEW_KEYS, extras)


def attach_send_to(window: QMainWindow, mode: str, targets, handler) -> QMenu:
    """Fill (or refill) File > Send to with one action per sibling mode."""
    menu = getattr(window, "send_to_menu", None)
    if menu is None:
        menu = window.file_menu.addMenu(tr("Send to…"))
        menu.setObjectName(f"{mode}_send_to_menu")
        window.send_to_menu = menu
    else:
        menu.clear()
    for mode_id, label in targets:
        action = menu.addAction(tr("Send to {mode}", mode=label))
        action.setObjectName(f"{mode}_menu_send_to_{mode_id}")
        action.triggered.connect(lambda _checked=False, target=mode_id: handler(target))
    return menu


def dropped_images(mime: QMimeData) -> list[Path]:
    """Return the local image files carried by mime, in drop order."""
    if not mime.hasUrls():
        return []
    paths = [Path(url.toLocalFile()) for url in mime.urls() if url.isLocalFile()]
    return [path for path in paths if path.suffix.lower() in IMAGE_SUFFIXES]


def handle_drag_enter(window: MainWindow, event: QDragEnterEvent) -> None:
    """Accept a drag carrying at least one local image file, ignore the rest."""
    if dropped_images(event.mimeData()):
        event.acceptProposedAction()
    else:
        event.ignore()


def handle_drop(window: MainWindow, event: QDropEvent) -> None:
    """Open the first image of a drop, or report that the drop was ignored."""
    images = dropped_images(event.mimeData())
    if not images:
        window.status("Ignored: no image in the drop")
        event.ignore()
        return
    event.acceptProposedAction()
    window.open_path(images[0])


def connect_shutdown(window: MainWindow) -> None:
    """Stop the window's helper threads when the application quits."""
    app = QApplication.instance()
    if app is not None:
        app.aboutToQuit.connect(window.shutdown)


__all__ = [
    "IMAGE_SUFFIXES",
    "add_action",
    "attach_send_to",
    "build_actions",
    "build_menus",
    "connect_shutdown",
    "dropped_images",
    "handle_drag_enter",
    "handle_drop",
]
