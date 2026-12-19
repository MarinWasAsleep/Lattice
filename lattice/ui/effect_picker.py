"""The effect picker popover: four creative families behind one search field.

Adding an effect used to mean scrolling a combo box of twenty-two names. This popover keeps
the registry as its only source of truth — :func:`catalogue` is rebuilt from ``list_effects()``
on every open, so an effect registered by a plugin can never be missing from the list — and
groups it into the families an artist actually thinks in: the tape and screen look, the
pixel-warping look, the colour and light look, and the print screen. Every entry carries a
one-line plain-English description, and the search field matches names, ids, families and
those descriptions, so a newcomer can find "streaks" without knowing the words "pixel sort".
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass

from PySide6.QtCore import QPoint, Qt, Signal
from PySide6.QtGui import QFont, QKeyEvent, QMouseEvent
from PySide6.QtWidgets import (
    QFrame,
    QLabel,
    QLineEdit,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

import lattice.effects  # noqa: F401  (registers every effect this popover lists)
from lattice.i18n import tr, translations
from lattice.registry import EffectInfo, list_effects

ANALOGUE = "Analogue & signal"
DISTORTION = "Distortion & pixel"
COLOUR = "Colour & light"
HALFTONE = "Halftone & print"
OTHER = "Plugins"

# The four families, in the order they are shown, each naming its effects in display order.
FAMILIES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (ANALOGUE, ("ntsc", "crt", "scanlines", "noise", "film_grain")),
    (
        DISTORTION,
        (
            "pixel_sort",
            "displace",
            "cell_displace",
            "bytemosh",
            "jpeg_glitch",
            "channel_shift",
            "rgb_shift",
            "chromatic_aberration",
            "feedback",
            "echo",
            "tile_mirror",
            "wipe",
            "fluted_glass",
            "slit_scan",
            "anaglyph_3d",
            "pixel_outline",
        ),
    ),
    (COLOUR, ("glow", "recolor", "posterize", "gaussian_blur", "sharpen")),
    (HALFTONE, ("halftone_cmyk", "riso_print", "photocopy")),
)

# One plain-English line per effect: what the viewer sees, not how the code works. Any
# effect this table does not know (a plugin, a newer build) still gets a line of its own.
DESCRIPTIONS: dict[str, str] = {
    "ntsc": "Broadcast tape look: colour bleed, ghosting and tracking noise.",
    "crt": "Curved glass with scanlines, an aperture mask and bloom.",
    "scanlines": "Dark horizontal lines across the frame, like a monitor seen close up.",
    "noise": "Random grain over the whole image, in colour or in black and white.",
    "pixel_sort": "Pixels of similar brightness stretch into long streaks.",
    "displace": "Pushes pixels around using the picture or noise as a height map.",
    "cell_displace": "Cuts the image into cells and shifts each one out of place.",
    "bytemosh": "Reads the raw bytes of the frame as pixels and mangles whole windows.",
    "jpeg_glitch": "Broken compression blocks and corrupted scanlines.",
    "channel_shift": "Moves, scales or rotates the colour channels against each other.",
    "rgb_shift": "Slides red and blue apart, so edges split into colour fringes.",
    "chromatic_aberration": "Blurs each colour channel by a different amount, like a cheap lens.",
    "feedback": "Feeds the frame back into itself, repeating and decaying.",
    "echo": "Stamps fading copies of the picture at an offset.",
    "tile_mirror": "Repeats the image in a seamless grid, mirrored or straight.",
    "wipe": "Fades the picture along an angle, as if wiping it off the frame.",
    "film_grain": "Analog film grain with a soft halation around bright areas.",
    "fluted_glass": "Refracts the picture through the ridges of fluted glass.",
    "slit_scan": "Shears the frame along one slit, like a slit-scan camera.",
    "anaglyph_3d": "Red and cyan relief from two shifted views of the frame.",
    "pixel_outline": "Draws a crisp outline around each block of similar tone.",
    "riso_print": "Risograph overprint: spot inks, drift and dot gain.",
    "photocopy": "Hard black and white copy with toner bleed and dust.",
    "glow": "Makes the bright areas bleed a soft halo of light.",
    "recolor": "Maps the tones onto a palette you choose.",
    "posterize": "Flattens the tones down to a few hard levels.",
    "gaussian_blur": "Softens everything with a smooth, even blur.",
    "sharpen": "Brings edge contrast back to fight a soft image.",
    "halftone_cmyk": "Four-colour print: angled cyan, magenta, yellow and black dot screens.",
}
PLUGIN_DESCRIPTION = "Extra effect shipped by a plugin: it applies its own look to the frame."
MUTED = "#8A8A90"
POPOVER_WIDTH = 360
POPOVER_MAX_WIDTH = 520
POPOVER_HEIGHT = 420
ANCHOR_GAP = 4

POPOVER_STYLE = f"""
QFrame#effect_picker {{
    background-color: #1C1C1F;
    border: 1px solid #2A2A2E;
    border-radius: 8px;
}}
QLineEdit#effect_picker_search {{
    background-color: #141416;
    border: 1px solid #2A2A2E;
    border-radius: 6px;
    color: #EDEDED;
    padding: 5px 8px;
}}
QLabel#effect_picker_category {{
    color: {MUTED};
    font-size: 11px;
    font-weight: 600;
    padding: 10px 2px 3px 2px;
    min-height: 14px;
}}
QFrame#effect_picker_item {{
    background: transparent;
    border: none;
    border-radius: 6px;
}}
QFrame#effect_picker_item:hover {{ background-color: #26262B; }}
QLabel#effect_picker_name {{ background: transparent; color: #EDEDED; }}
QLabel#effect_picker_description {{ background: transparent; color: {MUTED}; }}
QLabel#effect_picker_empty {{ background: transparent; color: {MUTED}; padding: 12px 4px; }}
QScrollArea#effect_picker_list {{ background: transparent; border: none; }}
QWidget#effect_picker_body {{ background: transparent; }}
"""


@dataclass(frozen=True)
class EffectEntry:
    """One line of the catalogue: the effect, its family and what it does to the picture."""

    id: str
    name: str
    family: str
    description: str


# family -> rank of the family, effect id -> position inside it, so entries come out in the
# order the families and their effect lists declare.
_RANK: dict[str, tuple[int, int]] = {
    effect_id: (family_rank, index)
    for family_rank, (_family, ids) in enumerate(FAMILIES)
    for index, effect_id in enumerate(ids)
}


def family_of(effect_id: str) -> str:
    """Return the family an effect belongs to, or the plugins family for an unknown id."""
    rank = _RANK.get(effect_id)
    return FAMILIES[rank[0]][0] if rank is not None else OTHER


def description_of(effect_id: str) -> str:
    """Return the one-line description of an effect, with a fallback for plugins."""
    return DESCRIPTIONS.get(effect_id, PLUGIN_DESCRIPTION)


def _entry(info: EffectInfo) -> EffectEntry:
    """Return the catalogue line of one registry record."""
    return EffectEntry(info.id, info.name, family_of(info.id), description_of(info.id))


def _fold(text: str) -> str:
    """Casefold and strip accents, so "traînées" and "trainees" search the same."""
    decomposed = unicodedata.normalize("NFD", text)
    return "".join(
        char for char in decomposed if unicodedata.category(char) != "Mn"
    ).casefold()


def catalogue() -> list[EffectEntry]:
    """Return one entry per registered effect, family by family.

    This reads the registry every time instead of snapshotting it, which is what keeps the
    popover complete: an effect registered after import (a plugin) still shows up.
    """
    unknown = (len(FAMILIES), 0)
    entries = [_entry(info) for info in list_effects()]
    return sorted(entries, key=lambda entry: (_RANK.get(entry.id, unknown), entry.name))


EFFECT_CATALOGUE: tuple[EffectEntry, ...] = tuple(catalogue())


class EffectPickerRow(QFrame):
    """One clickable effect of the popover: a bold name and its muted description."""

    chosen = Signal(str)

    def __init__(self, entry: EffectEntry, parent: QWidget | None = None) -> None:
        """Build the row of one catalogue entry."""
        super().__init__(parent)
        self.entry = entry
        self.setObjectName("effect_picker_item")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setToolTip(tr(entry.description))
        self.setAccessibleName(tr(entry.name))
        name = QLabel(tr(entry.name), self)
        name.setObjectName("effect_picker_name")
        bold = QFont(name.font())
        bold.setBold(True)
        name.setFont(bold)
        description = QLabel(tr(entry.description), self)
        description.setObjectName("effect_picker_description")
        description.setWordWrap(True)
        column = QVBoxLayout(self)
        column.setContentsMargins(8, 5, 8, 5)
        column.setSpacing(1)
        column.addWidget(name)
        column.addWidget(description)
        self.name_label = name
        self.description_label = description

    def matches(self, needle: str) -> bool:
        """Return True when the entry matches needle in any supported language.

        The haystack holds the English source strings of the name, id, family and
        description plus every catalogue translation of them, so a French query
        ("flou", "traînées") finds its effect even while the UI is in English.
        Matching is case-insensitive and accent-friendly.
        """
        if not needle.strip():
            return True
        folded_needle = _fold(needle)
        fields = (self.entry.name, self.entry.id, self.entry.family, self.entry.description)
        haystack = " ".join(
            part
            for field in fields
            for part in (field, *translations(field))
        )
        return folded_needle in _fold(haystack)

    def choose(self) -> None:
        """Announce the click, once."""
        self.chosen.emit(self.entry.id)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 (Qt signature)
        """Choose the effect on Enter or Space, the way a button answers the keyboard."""
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            event.accept()
            self.choose()
            return
        super().keyPressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 (Qt signature)
        """Choose the effect on a left-button release inside the row."""
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(
            event.position().toPoint()
        ):
            event.accept()
            self.choose()
            return
        super().mouseReleaseEvent(event)


class EffectPickerPopover(QFrame):
    """A searchable, categorized list of every registered effect, shown under a button."""

    effect_chosen = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        """Build the search field and the empty list; rebuild() fills the rows."""
        super().__init__(parent, Qt.WindowType.Popup)
        self.setObjectName("effect_picker")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setStyleSheet(POPOVER_STYLE)
        self.setMinimumWidth(POPOVER_WIDTH)
        self.search = QLineEdit(self)
        self.search.setObjectName("effect_picker_search")
        self.search.setPlaceholderText(tr("Search effects..."))
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._apply_filter)
        self.list = QScrollArea(self)
        self.list.setObjectName("effect_picker_list")
        self.list.setWidgetResizable(True)
        self.list.setFrameShape(QFrame.Shape.NoFrame)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._body = QWidget(self.list)
        self._body.setObjectName("effect_picker_body")
        self._column = QVBoxLayout(self._body)
        self._column.setContentsMargins(2, 0, 2, 2)
        self._column.setSpacing(1)
        self.list.setWidget(self._body)
        self._empty = QLabel(tr("No effect matches this search."), self._body)
        self._empty.setObjectName("effect_picker_empty")
        self._empty.setWordWrap(True)
        # The empty label owns a permanent place in the column, above the stretch:
        # it is shown only when no row matches, never re-inserted while painting.
        self._column.addWidget(self._empty)
        self._empty.hide()
        self._column.addStretch(1)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 8, 8, 8)
        outer.setSpacing(6)
        outer.addWidget(self.search)
        outer.addWidget(self.list, 1)
        self.rows: list[EffectPickerRow] = []
        self._headers: dict[str, QLabel] = {}
        self.rebuild()

    def entries(self) -> list[EffectEntry]:
        """Return the catalogue the rows were built from."""
        return [row.entry for row in self.rows]

    def rebuild(self) -> None:
        """Rebuild every row from the registry: the way a plugin effect gets listed."""
        for row in self.rows:
            self._column.removeWidget(row)
            row.deleteLater()
        for header in self._headers.values():
            self._column.removeWidget(header)
            header.deleteLater()
        self.rows, self._headers = [], {}
        family: str | None = None
        for entry in catalogue():
            if entry.family != family:
                family = entry.family
                header = QLabel(tr(entry.family).upper(), self._body)
                header.setObjectName("effect_picker_category")
                self._headers[family] = header
                self._add(header)
            row = EffectPickerRow(entry, self._body)
            row.chosen.connect(self._on_chosen)
            self.rows.append(row)
            self._add(row)
        self._apply_filter(self.search.text())

    def _add(self, widget: QWidget) -> None:
        """Insert a widget above the trailing stretch, which stays where it was built."""
        self._column.insertWidget(self._column.count() - 1, widget)

    def row_for(self, effect_id: str) -> EffectPickerRow | None:
        """Return the row of one effect, or None when it is not listed."""
        for row in self.rows:
            if row.entry.id == effect_id:
                return row
        return None

    def visible_entries(self) -> list[EffectEntry]:
        """Return the entries the current search leaves visible, in display order."""
        return [row.entry for row in self.rows if row.isVisibleTo(self._body)]

    def _apply_filter(self, text: str) -> None:
        """Hide the rows that do not match text, and the family headers left empty."""
        needle = text.strip()
        shown: dict[str, bool] = {family: False for family in self._headers}
        for row in self.rows:
            visible = row.matches(needle)
            row.setVisible(visible)
            if visible:
                shown[row.entry.family] = True
        for family, header in self._headers.items():
            header.setVisible(shown.get(family, False))
        self._empty.setVisible(not any(shown.values()))

    def _on_chosen(self, effect_id: str) -> None:
        """Relay a click, then close the popover."""
        self.effect_chosen.emit(effect_id)
        self.close()

    def open_for(self, anchor: QWidget) -> None:
        """Show the popover just under anchor, clamped to the screen it sits on."""
        self.rebuild()
        self.search.clear()
        self.search.setFocus(Qt.FocusReason.PopupFocusReason)
        width = max(anchor.width(), POPOVER_WIDTH)
        height = min(self.sizeHint().height(), POPOVER_HEIGHT)
        corner = anchor.mapToGlobal(QPoint(0, anchor.height() + ANCHOR_GAP))
        screen = anchor.screen()
        if screen is None:
            self.move(corner)
            self.resize(width, height)
        else:
            area = screen.availableGeometry()
            width = min(max(width, POPOVER_WIDTH), POPOVER_MAX_WIDTH, area.width())
            height = min(height, area.height())
            x = min(max(corner.x(), area.left()), area.right() - width)
            y = min(corner.y(), area.bottom() - height)
            self.setGeometry(max(area.left(), x), max(area.top(), y), width, height)
        self.show()
        self.raise_()

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 (Qt signature)
        """Close on Escape, the way every popover is expected to."""
        if event.key() == Qt.Key.Key_Escape:
            event.accept()
            self.close()
            return
        super().keyPressEvent(event)


__all__ = [
    "EFFECT_CATALOGUE",
    "FAMILIES",
    "DESCRIPTIONS",
    "EffectEntry",
    "EffectPickerPopover",
    "EffectPickerRow",
    "catalogue",
    "description_of",
    "family_of",
]
