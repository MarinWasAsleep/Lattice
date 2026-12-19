"""Shared empty state: the guidance shown while no image is loaded."""

from __future__ import annotations

from collections.abc import Callable, Sequence

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from lattice.i18n import tr

DEFAULT_TEXT = "Open an image to start."
_SAMPLE_STYLE = (
    "QPushButton#empty_sample_button {"
    " background-color: transparent; color: #A3A3A8;"
    " border: 1px solid #2A2A2E; border-radius: 6px; padding: 4px 10px; }"
    "QPushButton#empty_sample_button:hover {"
    " background-color: #1C1C1F; color: #EDEDED; border-color: #3A3A40; }"
)


class EmptyState(QWidget):
    """A centred placeholder telling the user what to do with an empty workspace.

    The guidance text is the whole widget by default, so every existing caller keeps its
    exact behaviour. ``set_samples`` optionally adds a quiet row of example buttons under
    that text; the row stays hidden until samples are really offered.
    """

    def __init__(self, text: str | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("empty_state")
        self.label = QLabel(text if text is not None else DEFAULT_TEXT, self)
        self.label.setObjectName("empty_state_text")
        self.label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.label.setWordWrap(True)
        self.sample_buttons: list[QPushButton] = []
        self._samples_container = QWidget(self)
        self._samples_container.setObjectName("empty_samples")
        samples_layout = QVBoxLayout(self._samples_container)
        samples_layout.setContentsMargins(0, 0, 0, 0)
        samples_layout.setSpacing(8)
        self.samples_label = QLabel(tr("Try a sample:"), self._samples_container)
        self.samples_label.setObjectName("empty_samples_label")
        self.samples_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.samples_label.setStyleSheet(
            "color: #6B6B6B; font-size: 10pt; background: transparent;"
        )
        samples_layout.addWidget(self.samples_label)
        self._samples_row = QWidget(self._samples_container)
        self._samples_row.setObjectName("empty_samples_row")
        self._samples_row_layout = QHBoxLayout(self._samples_row)
        self._samples_row_layout.setContentsMargins(0, 0, 0, 0)
        self._samples_row_layout.setSpacing(8)
        self._samples_row_layout.addStretch(1)
        self._samples_row_layout.addStretch(1)
        samples_layout.addWidget(self._samples_row)
        self._samples_container.setVisible(False)

        layout = QVBoxLayout(self)
        layout.addStretch(1)
        layout.addWidget(self.label)
        layout.addWidget(self._samples_container)
        layout.addStretch(1)

    def set_message(self, text: str) -> None:
        """Replace the guidance text."""
        self.label.setText(text)

    def message(self) -> str:
        """Return the current guidance text."""
        return self.label.text()

    def set_samples(
        self,
        entries: Sequence[tuple[str, str]],
        on_select: Callable[[str], None],
    ) -> None:
        """Offer entries as a discreet row under the message.

        Each entry is ``(sample_id, label)``; clicking a button calls ``on_select`` with
        its id. Calling the method again replaces the previous row instead of stacking a
        second one, and an empty sequence hides the row entirely.
        """
        for button in self.sample_buttons:
            self._samples_row_layout.removeWidget(button)
            button.deleteLater()
        self.sample_buttons = []
        # The two stretches stay at the ends: buttons are inserted before the trailing one.
        for index, (sample_id, label) in enumerate(entries):
            button = QPushButton(label, self._samples_row)
            button.setObjectName("empty_sample_button")
            button.setStyleSheet(_SAMPLE_STYLE)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.clicked.connect(
                lambda _checked=False, selected=str(sample_id): on_select(selected)
            )
            self._samples_row_layout.insertWidget(index + 1, button)
            self.sample_buttons.append(button)
        self._samples_container.setVisible(bool(self.sample_buttons))


__all__ = ["DEFAULT_TEXT", "EmptyState"]
