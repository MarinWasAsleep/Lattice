"""The one Lattice window: Dither, Glyph and Glitch as three tabs of a single application.

Lattice shipped three separate programs, each its own ``QMainWindow`` with its own docks, its
own toolbar and its own process. A user who wanted to dither a photo and then run the result
through a glitch pass had to export, close, reopen, reimport. Version 1.0 puts the three modes
in one window, so an image can move from tab to tab without leaving the application.

The design keeps each mode intact rather than rewriting it. A mode is still the ``QMainWindow``
it always was — its docks, toolbar, spec, worker and bridge are untouched — but it is shown as
the *content of a tab* instead of as a top-level window. That is what the code below does, and
it is the whole of it: no mode knows it is a tab.

Why a tab holding a QMainWindow instead of merging the three into one window class: the three
windows differ in their docks, their panels and their controllers, but they share the engine
completely. Merging them would mean rewriting 1 500 lines and re-proving every behaviour; a
container proves the same coupling with none of that risk.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from typing import Protocol, cast

from PySide6.QtCore import QByteArray, QSettings, QSize, Qt
from PySide6.QtGui import QAction, QIcon, QKeySequence
from PySide6.QtWidgets import (
    QApplication,
    QMainWindow,
    QMenu,
    QMessageBox,
    QStatusBar,
    QTabWidget,
    QWidget,
)

from lattice import APP_NAME, __version__
from lattice.app import RESOURCES
from lattice.i18n import (
    SUPPORTED_LANGUAGES,
    current_language,
    save_language,
    tr,
)
from lattice.types import RGB8, Image
from lattice.ui.geometry import WINDOW_MIN_HEIGHT
from lattice.ui.screen import clamp_to_area

LOGGER = logging.getLogger(__name__)

SETTINGS_NAME = "Lattice"
GEOMETRY_KEY = "window/geometry"
FULLSCREEN_KEY = "window/fullscreen"
STATUS_MS = 5000

# Order matters: the tabs are numbered, and Ctrl+1..3 walk them.
MODES: tuple[str, ...] = ("dither", "glyph", "glitch")


class ModeWindowProtocol(Protocol):
    """Cross-tab transfer contract implemented by every mode's MainWindow."""

    def render_current_full(self) -> RGB8 | None: ...

    def receive_image(self, image: RGB8 | Image, *, source_label: str | None = None) -> bool: ...

    def set_transfer_targets(
        self,
        targets: Sequence[tuple[str, str]],
        handler: Callable[[str], object],
    ) -> None: ...

    def statusBar(self) -> QStatusBar: ...

    def shutdown(self) -> None: ...


def mode_title(mode: str) -> str:
    """Return the tab label of one mode."""
    return {"dither": "Dither", "glyph": "Glyph", "glitch": "Glitch"}[mode]


def build_mode_window(mode: str, parent: QWidget | None = None) -> QMainWindow:
    """Return the main window of one mode, built on demand.

    Imported here rather than at module level: opening Lattice should not pay for the three
    mode windows, and a mode whose dependencies are missing must not take the others down.
    """
    import importlib

    if mode == "dither":
        module = importlib.import_module("lattice.modes.dither.ui.main_window")
        window = module.MainWindow(parent)
    else:
        module = importlib.import_module(f"lattice.modes.{mode}.window")
        window = module.MainWindow(parent)
    return window


class MainWindow(QMainWindow):
    """The Lattice window: a tab per mode, one settings object, one title."""

    def __init__(self, parent: QWidget | None = None) -> None:
        """Build the tab widget and open every mode inside it."""
        super().__init__(parent)
        self.setWindowTitle(f"{APP_NAME} {__version__}")
        # No fixed size: a 1440x900 default is taller than a 1366x768 laptop screen and put the
        # status bar out of reach. The height floor is explicit and small; the width is left to
        # the layout, which needs more room than a fixed floor would allow for Dither.
        self.setMinimumHeight(WINDOW_MIN_HEIGHT)
        self._settings = QSettings(SETTINGS_NAME, SETTINGS_NAME)

        self.tabs = QTabWidget(self)
        self.tabs.setDocumentMode(True)
        self.setCentralWidget(self.tabs)

        self.windows: dict[str, QMainWindow] = {}
        self.tabs.setObjectName("mode_tabs")
        self.tabs.tabBar().setObjectName("mode_tabbar")
        self.tabs.tabBar().setDrawBase(False)
        self.tabs.setIconSize(QSize(20, 20))
        for index, mode in enumerate(MODES):
            window = build_mode_window(mode, self.tabs)
            self.windows[mode] = window
            # The stylesheet colours each tab through this property, so the mode you are in is
            # readable from the tab bar alone.
            window.setProperty("mode", mode)
            icon = RESOURCES / f"icon-{mode}.svg"
            self.tabs.addTab(window, QIcon(str(icon)) if icon.is_file() else QIcon(),
                             mode_title(mode))
            self.tabs.setTabToolTip(index, f"{mode_title(mode)} — {mode}")
            # A QMainWindow used as tab content keeps its own Window flag, so QTabWidget adds
            # it but never shows it (the tab comes up blank) and never hides it either when
            # another tab is selected. Dropping that flag is all it takes: with it gone the
            # widget behaves exactly like the plain pages in the minimal reproduction.
            window.setWindowFlags(window.windowFlags() & ~Qt.WindowType.Window)
            # One menu bar for the whole window: the shell shows the active mode's menus.
            window.menuBar().hide()

        self.tabs.currentChanged.connect(self._remember_tab)
        self.tabs.currentChanged.connect(self._update_transfer_actions)
        self._build_view_menu()
        self._build_transfer_menu()
        self._build_help_menu()
        self.tabs.currentChanged.connect(self._sync_menu_bar)
        self._wire_mode_toolbars()
        self._restore_tab()
        self._update_transfer_actions()
        self._sync_menu_bar()
        self._restore_window()

    def current_mode(self) -> str:
        """Return the mode of the visible tab."""
        return MODES[self.tabs.currentIndex()]

    def show_mode(self, mode: str) -> None:
        """Bring one mode's tab to the front, by name."""
        if mode not in self.windows:
            raise ValueError(f"unknown mode: {mode!r}")
        self.tabs.setCurrentIndex(MODES.index(mode))

    def transfer_to_mode(self, target_mode: str) -> bool:
        """Send the active tab's full-resolution render to target_mode and activate it."""
        return self.send_render_to_mode(self.current_mode(), target_mode)

    def send_render_to_mode(self, source_mode: str, target_mode: str) -> bool:
        """Render source_mode at full resolution and load the result into target_mode.

        Non-destructive: leaves disk files and the source tab's image untouched, then switches
        the active tab to target_mode. Returns True on success, False otherwise.
        """
        if source_mode not in self.windows:
            raise ValueError(f"unknown mode: {source_mode!r}")
        if target_mode not in self.windows:
            raise ValueError(f"unknown mode: {target_mode!r}")
        source_window = cast(ModeWindowProtocol, self.windows[source_mode])
        if source_mode == target_mode:
            source_window.statusBar().showMessage(
                f"Already in {mode_title(target_mode)}.", STATUS_MS
            )
            return False
        target_window = cast(ModeWindowProtocol, self.windows[target_mode])
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            try:
                rendered = source_window.render_current_full()
            except Exception as exc:  # noqa: BLE001 - report render errors cleanly in status bar
                LOGGER.warning("transfer %s -> %s failed: %s", source_mode, target_mode, exc)
                source_window.statusBar().showMessage(f"Cannot render: {exc}", STATUS_MS)
                return False
            if rendered is None:
                return False
            accepted = target_window.receive_image(
                rendered, source_label=mode_title(source_mode)
            )
        finally:
            QApplication.restoreOverrideCursor()
        if not accepted:
            return False
        self.show_mode(target_mode)
        return True

    # --- window size, fullscreen ------------------------------------------------------

    def _build_view_menu(self) -> None:
        """Add fullscreen and a shortcut per mode to every mode's View menu."""
        views = [menu for w in self.windows.values()
                 if (menu := getattr(w, "view_menu", None)) is not None]
        self.fullscreen_action = QAction(tr("Fullscreen"), self)
        self.fullscreen_action.setShortcut(QKeySequence("F11"))
        self.fullscreen_action.setCheckable(True)
        self.fullscreen_action.triggered.connect(self.toggle_fullscreen)
        self.addAction(self.fullscreen_action)
        for view in views:
            view.addSeparator()
            view.addAction(self.fullscreen_action)

        # Escape leaves fullscreen only while in it, so it keeps working as a field shortcut the
        # rest of the time. Disabled outside fullscreen is what expresses that.
        self.leave_fullscreen = QAction(self)
        self.leave_fullscreen.setShortcut(QKeySequence("Esc"))
        self.leave_fullscreen.setEnabled(False)
        self.leave_fullscreen.triggered.connect(lambda: self.set_fullscreen(False))
        self.addAction(self.leave_fullscreen)

        self.mode_actions: list[QAction] = []
        for index, mode in enumerate(MODES):
            action = QAction(mode_title(mode), self)
            action.setShortcut(QKeySequence(f"Ctrl+{index + 1}"))
            action.triggered.connect(lambda _checked=False, name=mode: self.show_mode(name))
            self.addAction(action)
            self.mode_actions.append(action)
        for view in views:
            view.addSeparator()
            view.addActions(self.mode_actions)

    def _build_transfer_menu(self) -> None:
        """Add Transfer menu with Send to <mode> actions and Ctrl+Shift+1..3 shortcuts."""
        self.transfer_menu = QMenu(tr("Transfer"), self)
        self.send_actions: dict[str, QAction] = {}
        for index, mode in enumerate(MODES):
            action = QAction(tr("Send to {mode}", mode=mode_title(mode)), self)
            action.setObjectName(f"send_to_{mode}")
            action.setShortcut(QKeySequence(f"Ctrl+Shift+{index + 1}"))
            action.triggered.connect(
                lambda _checked=False, target=mode: self.transfer_to_mode(target)
            )
            self.addAction(action)
            self.transfer_menu.addAction(action)
            self.send_actions[mode] = action

    def _build_help_menu(self) -> None:
        """Add Help: the interface language and About."""
        self.help_menu = QMenu(tr("Help"), self)
        languages = self.help_menu.addMenu(tr("Language"))
        names = {"en": "English", "fr": "Français"}
        for code in SUPPORTED_LANGUAGES:
            action = languages.addAction(names.get(code, code))
            action.setObjectName(f"language_{code}")
            action.setCheckable(True)
            action.setChecked(code == current_language())
            action.triggered.connect(lambda _checked=False, c=code: self._choose_language(c))
        self.help_menu.addSeparator()
        about = self.help_menu.addAction(tr("About Lattice"))
        about.setObjectName("about")
        about.triggered.connect(
            lambda: QMessageBox.about(self, APP_NAME, f"{APP_NAME} {__version__}"))

    def _choose_language(self, code: str) -> None:
        """Remember the language; the interface is built once, so it applies on restart."""
        save_language(code)
        for action in self.help_menu.findChildren(QAction):
            if action.objectName().startswith("language_"):
                action.setChecked(action.objectName() == f"language_{code}")
        self.windows[self.current_mode()].statusBar().showMessage(
            tr("Restart Lattice to apply the language."), STATUS_MS)

    def _sync_menu_bar(self, _index: int = -1) -> None:
        """Show the active mode's File, Edit and View, then Transfer and Help."""
        bar = self.menuBar()
        for action in list(bar.actions()):
            bar.removeAction(action)
        bar.addActions(self.windows[self.current_mode()].menuBar().actions())
        bar.addAction(self.transfer_menu.menuAction())
        bar.addAction(self.help_menu.menuAction())

    def _wire_mode_toolbars(self) -> None:
        """Fill every mode's File > Send to with its two siblings."""
        for source_mode, mode_window in self.windows.items():
            targets = [(mode, mode_title(mode)) for mode in MODES if mode != source_mode]
            setter = getattr(mode_window, "set_transfer_targets", None)
            if setter is not None:
                setter(
                    targets,
                    lambda target, src=source_mode: self.send_render_to_mode(src, target),
                )

    def _update_transfer_actions(self, _index: int = -1) -> None:
        """Disable sending the active tab to itself and enable the other two targets."""
        active = self.current_mode()
        for mode, action in self.send_actions.items():
            action.setEnabled(mode != active)

    def set_fullscreen(self, on: bool) -> None:
        """Enter or leave fullscreen, keeping the check state in step with reality."""
        if on == self.isFullScreen():
            return
        if on:
            self.showFullScreen()
        else:
            self.showNormal()
        self.fullscreen_action.setChecked(on)
        self.leave_fullscreen.setEnabled(on)

    def toggle_fullscreen(self) -> None:
        """Flip between fullscreen and normal."""
        self.set_fullscreen(not self.isFullScreen())

    def available_area(self):
        """Return the screen area this window may use, margins excluded.

        The screen the window sits on is preferred; at startup, before any move, that is the
        primary screen.
        """
        screen = self.screen() or QApplication.primaryScreen()
        return screen.availableGeometry()

    def _restore_window(self) -> None:
        """Open at the size of the screen, or at the saved size if the screen can hold it."""
        area = self.available_area()
        stored = self._settings.value(GEOMETRY_KEY)
        if isinstance(stored, QByteArray) and not stored.isEmpty():
            # restoreGeometry first, then corrected: a rectangle saved on a bigger screen would
            # otherwise reopen taller than this display, its bottom edge off the screen and out
            # of reach.
            self.restoreGeometry(stored)
            self.setGeometry(clamp_to_area(self.geometry(), area))
        else:
            self.resize(area.size())
        if self._settings.value(FULLSCREEN_KEY, False, type=bool):
            self.set_fullscreen(True)

    def _remember_window(self) -> None:
        """Persist the geometry to come back to, and whether the window was fullscreen.

        Saved through ``saveGeometry`` because that is the only form ``restoreGeometry`` accepts;
        while fullscreen it records the normal geometry, which is the size to come back to.
        """
        self._settings.setValue(GEOMETRY_KEY, self.saveGeometry())
        self._settings.setValue(FULLSCREEN_KEY, self.isFullScreen())

    def shutdown(self) -> None:
        """Stop the helper threads of every mode, not only the visible one.

        Each mode runs its own render worker on a thread; leaving two of them running would
        keep the process alive after the window closes.
        """
        for mode, window in self.windows.items():
            stopper = getattr(window, "shutdown", None)
            if stopper is None:
                LOGGER.warning("%s window has no shutdown()", mode)
                continue
            stopper()

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt signature)
        """Remember the window size, then stop every mode before closing."""
        self._remember_window()
        self.shutdown()
        super().closeEvent(event)

    def _remember_tab(self, index: int) -> None:
        """Persist the visible tab so Lattice reopens on the mode last used."""
        if 0 <= index < len(MODES):
            self._settings.setValue("window/mode", MODES[index])

    def _restore_tab(self) -> None:
        """Reopen on the last used tab, falling back to the first."""
        stored = self._settings.value("window/mode", MODES[0])
        if stored in self.windows:
            self.show_mode(str(stored))


def main(argv: list[str] | None = None) -> int:
    """Start the Lattice window and return the Qt exit code."""
    import sys

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    arguments = list(sys.argv[1:] if argv is None else argv)
    app = QApplication.instance() or QApplication(arguments)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(__version__)
    window = MainWindow()
    app.aboutToQuit.connect(window.shutdown)
    window.show()
    LOGGER.info("%s %s window shown", APP_NAME, __version__)
    return app.exec()


__all__ = ["MODES", "MainWindow", "build_mode_window", "main", "mode_title"]
