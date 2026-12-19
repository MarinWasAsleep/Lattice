"""Widgets specific to the unified studio shell (kept out of ``window.py`` for clarity)."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QButtonGroup, QHBoxLayout, QPushButton, QWidget

from lattice.i18n import tr

# The three base modes carry the same names as the menus, the window title and the
# shortcuts: "Glitch", never "Glitch/Raw" here and "Brut" in French.
MODE_BUTTONS: tuple[tuple[str, str], ...] = (
    ("dither", "Dither"),
    ("glyph", "Glyph"),
    ("glitch", "Glitch"),
)


class StudioModeBar(QWidget):
    """Three exclusive buttons that choose the base mode of the one studio pipeline."""

    mode_changed = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        """Build one checkable button per mode; the first is checked by default."""
        super().__init__(parent)
        self.setObjectName("studio_mode_bar")
        # Without WA_StyledBackground the QSS #studio_mode_bar border and background are
        # never painted: a plain QWidget does not draw its styled background by default.
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._buttons: dict[str, QPushButton] = {}
        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        for mode, label in MODE_BUTTONS:
            button = QPushButton(tr(label), self)
            button.setObjectName(f"mode_btn_{mode}")
            button.setCheckable(True)
            button.clicked.connect(lambda _checked=False, name=mode: self._on_clicked(name))
            self._group.addButton(button)
            layout.addWidget(button, 1)
            self._buttons[mode] = button
        self._buttons[MODE_BUTTONS[0][0]].setChecked(True)

    def _on_clicked(self, mode: str) -> None:
        """Announce the chosen mode once; re-clicking the active one changes nothing."""
        self.mode_changed.emit(mode)

    def button(self, mode: str) -> QPushButton | None:
        """Return the button of one mode, or None."""
        return self._buttons.get(mode)

    def mode(self) -> str:
        """Return the mode whose button is checked."""
        for mode, button in self._buttons.items():
            if button.isChecked():
                return mode
        return MODE_BUTTONS[0][0]

    def set_mode(self, mode: str) -> None:
        """Check the button of mode without announcing a change."""
        button = self._buttons.get(mode)
        if button is None:
            raise ValueError(f"unknown mode: {mode!r}")
        for name, candidate in self._buttons.items():
            candidate.blockSignals(True)
            candidate.setChecked(name == mode)
            candidate.blockSignals(False)


__all__ = ["MODE_BUTTONS", "StudioModeBar"]
