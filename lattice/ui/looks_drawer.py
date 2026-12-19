"""The left Looks drawer: a fast, minimal catalogue of every saved Look.

The drawer is a model/view pair, not a stack of widgets: ``LooksListModel`` holds the
entries and the thumbnails, ``LooksFilterProxy`` narrows them by family and by a folded
search, and ``LookCardDelegate`` paints one 124 x 134 card per look. Rendering happens in
``LookThumbnailService`` on a private pool, so scrolling never blocks the GUI thread; a
card shows a sober flat plate until its thumbnail arrives, with no spinner.

The drawer never owns the document. It emits ``look_activated`` and the CRUD signals and
lets ``lattice.window`` apply, save, rename, duplicate or delete a look through
``lattice.ui.looks_catalog``.
"""

from __future__ import annotations

import logging

import numpy as np
from PySide6.QtCore import (
    QAbstractListModel,
    QModelIndex,
    QPoint,
    QRect,
    QSize,
    QSortFilterProxyModel,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QMenu,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from lattice.i18n import tr
from lattice.ui.look_thumbnails import THUMB_WIDTH, LookThumbnailService
from lattice.ui.looks_catalog import LOOK_FAMILIES, LookEntry, matches_query

LOGGER = logging.getLogger(__name__)

DRAWER_WIDTH = 280
CARD_WIDTH = 124
CARD_HEIGHT = 134
THUMB_HEIGHT = 93
CARD_RADIUS = 8
THUMB_RADIUS = 6
SWATCH_SIDE = 8
SWATCH_GAP = 3
MAX_DRAWN_SWATCHES = 5
VISIBLE_PRIORITY = 1
NORMAL_PRIORITY = 0
PREFETCH_DELAY_MS = 1500
PLACEHOLDER = "#2A2A2E"
TEXT_COLOR = "#EDEDF0"
MUTED_COLOR = "#8A8A90"
HOVER_BORDER = "#5A5A62"
CARD_BACKGROUND = "#1C1C1F"
ENGINE_ACCENTS = {"dither": "#2EC4B6", "glyph": "#9BE15D", "glitch": "#E36BFF"}
FAMILY_LABELS: tuple[tuple[str, str], ...] = (
    ("all", "All"),
    ("arcade", "Arcade"),
    ("print", "Print"),
    ("terminal", "Terminal"),
    ("tape", "Tape"),
    ("broken", "Broken"),
    ("mine", "Mine"),
)

ENTRY_ROLE = Qt.ItemDataRole.UserRole + 1
THUMB_ROLE = Qt.ItemDataRole.UserRole + 2
SWATCHES_ROLE = Qt.ItemDataRole.UserRole + 3


class LooksListModel(QAbstractListModel):
    """The catalogue as a list model, with the GUI-thread ``QPixmap`` cache beside it."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._entries: list[LookEntry] = []
        self.pixmaps: dict[str, QPixmap] = {}
        self.extracted_swatches: dict[str, tuple[str, ...]] = {}

    def rowCount(self, parent: QModelIndex | None = None) -> int:  # noqa: N802 (Qt)
        """Return the number of looks; a list model never has children."""
        if parent is not None and parent.isValid():
            return 0
        return len(self._entries)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> object:
        """Expose the display name, the entry, its pixmap and its swatches."""
        if not index.isValid() or not 0 <= index.row() < len(self._entries):
            return None
        entry = self._entries[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            return entry.name
        if role == ENTRY_ROLE:
            return entry
        if role == THUMB_ROLE:
            return self.pixmaps.get(entry.id)
        if role == SWATCHES_ROLE:
            return self.extracted_swatches.get(entry.id) or entry.swatches
        return None

    def entry(self, row: int) -> LookEntry | None:
        """Return the entry at row, or None when row is outside the catalogue."""
        if 0 <= row < len(self._entries):
            return self._entries[row]
        return None

    def entries(self) -> list[LookEntry]:
        """Return the catalogue in display order."""
        return list(self._entries)

    def set_entries(self, entries: list[LookEntry]) -> None:
        """Replace the catalogue and drop every cached pixmap before a full reset."""
        self.beginResetModel()
        self._entries = list(entries)
        self.pixmaps.clear()
        self.endResetModel()

    def set_thumbnail(
        self, look_id: str, pixmap: QPixmap, swatches: tuple[str, ...],
    ) -> None:
        """Store one finished thumbnail and repaint only its row."""
        self.pixmaps[look_id] = pixmap
        if swatches:
            self.extracted_swatches[look_id] = tuple(swatches)
        for row, entry in enumerate(self._entries):
            if entry.id == look_id:
                index = self.index(row, 0)
                self.dataChanged.emit(
                    index, index, [THUMB_ROLE, SWATCHES_ROLE],
                )
                return

    def clear_pixmaps(self) -> None:
        """Forget every thumbnail after a source change, without touching the entries."""
        if not self.pixmaps:
            return
        self.pixmaps.clear()
        if self._entries:
            self.dataChanged.emit(
                self.index(0, 0), self.index(len(self._entries) - 1, 0), [THUMB_ROLE],
            )


class LooksFilterProxy(QSortFilterProxyModel):
    """Narrow the catalogue by active family and by folded, alias-aware search."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._family = "all"
        self._query = ""

    def set_family(self, family: str) -> None:
        """Keep only one family, or every look for the special value 'all'."""
        wanted = family if family in LOOK_FAMILIES else "all"
        if wanted == self._family:
            return
        self.beginFilterChange()
        self._family = wanted
        self.endFilterChange(QSortFilterProxyModel.Direction.Rows)

    def family(self) -> str:
        """Return the active family filter."""
        return self._family

    def set_query(self, query: str) -> None:
        """Fold and store the search text, then refilter."""
        wanted = str(query)
        if wanted == self._query:
            return
        self.beginFilterChange()
        self._query = wanted
        self.endFilterChange(QSortFilterProxyModel.Direction.Rows)

    def query(self) -> str:
        """Return the raw search text."""
        return self._query

    def entry(self, row: int) -> LookEntry | None:
        """Return the entry behind one proxy row."""
        index = self.index(row, 0)
        if not index.isValid():
            return None
        source = self.mapToSource(index)
        model = self.sourceModel()
        if not isinstance(model, LooksListModel):
            return None
        return model.entry(source.row())

    def filterAcceptsRow(self, source_row: int, source_parent: QModelIndex) -> bool:  # noqa: N802
        """Return True when the look survives both the family and the search."""
        model = self.sourceModel()
        if not isinstance(model, LooksListModel):
            return True
        entry = model.entry(source_row)
        if entry is None:
            return False
        if self._family != "all" and entry.family != self._family:
            return False
        return matches_query(entry, self._query)


class LookCardDelegate(QStyledItemDelegate):
    """Paint one 124 x 134 look card: thumbnail, name, swatches and engine."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.active_look_id: str | None = None

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:  # noqa: N802
        """Every card has the same fixed footprint, so the grid stays stable."""
        return QSize(CARD_WIDTH, CARD_HEIGHT)

    def paint(
        self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex,
    ) -> None:
        """Draw the card with no per-look widget and no spinner."""
        entry = index.data(ENTRY_ROLE)
        if not isinstance(entry, LookEntry):
            return
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        card = option.rect.adjusted(1, 1, -1, -1)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        active = entry.id == self.active_look_id

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(CARD_BACKGROUND))
        painter.drawRoundedRect(card, CARD_RADIUS, CARD_RADIUS)

        thumb = QRect(card.left(), card.top() + 4, card.width(), THUMB_HEIGHT)
        self._paint_thumbnail(painter, thumb, index.data(THUMB_ROLE))
        self._paint_name(painter, card, thumb, entry)
        self._paint_bottom(painter, card, index, entry)

        if active:
            pen = QPen(QColor(ENGINE_ACCENTS.get(entry.mode, TEXT_COLOR)), 2)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(
                card.adjusted(1, 1, -1, -1), CARD_RADIUS, CARD_RADIUS,
            )
        elif hovered:
            painter.setPen(QPen(QColor(HOVER_BORDER), 1))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(
                card.adjusted(1, 1, -1, -1), CARD_RADIUS, CARD_RADIUS,
            )
        painter.restore()

    def _paint_thumbnail(
        self, painter: QPainter, rect: QRect, pixmap: object,
    ) -> None:
        """Fill the rounded plate, then draw the thumbnail clipped inside it."""
        path = QPainterPath()
        path.addRoundedRect(
            float(rect.x()), float(rect.y()), float(rect.width()),
            float(rect.height()), THUMB_RADIUS, THUMB_RADIUS,
        )
        painter.save()
        painter.setClipPath(path)
        painter.fillRect(rect, QColor(PLACEHOLDER))
        if isinstance(pixmap, QPixmap) and not pixmap.isNull():
            scaled = pixmap.scaled(
                rect.size(),
                Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.SmoothTransformation,
            )
            x = rect.x() + (rect.width() - scaled.width()) // 2
            y = rect.y() + (rect.height() - scaled.height()) // 2
            painter.drawPixmap(QPoint(x, y), scaled)
        painter.restore()

    def _paint_name(
        self, painter: QPainter, card: QRect, thumb: QRect, entry: LookEntry,
    ) -> None:
        """Draw the elided look name at 12 px semi-bold."""
        font = QFont(painter.font())
        font.setPixelSize(12)
        font.setWeight(QFont.Weight.DemiBold)
        painter.setFont(font)
        painter.setPen(QColor(TEXT_COLOR))
        metrics = painter.fontMetrics()
        name = metrics.elidedText(
            entry.name, Qt.TextElideMode.ElideRight, max(1, card.width() - 4),
        )
        line = QRect(
            card.left() + 2, thumb.bottom() + 4, card.width() - 4, 14,
        )
        painter.drawText(
            line, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, name,
        )

    def _paint_bottom(
        self, painter: QPainter, card: QRect, index: QModelIndex, entry: LookEntry,
    ) -> None:
        """Draw the micro-swatches on the left and the engine name on the right."""
        top = card.bottom() - 17
        swatches = index.data(SWATCHES_ROLE)
        colours = list(swatches) if isinstance(swatches, (tuple, list)) else []
        painter.setPen(Qt.PenStyle.NoPen)
        for position, colour in enumerate(colours[:MAX_DRAWN_SWATCHES]):
            value = QColor(str(colour))
            if not value.isValid():
                continue
            x = card.left() + 2 + position * (SWATCH_SIDE + SWATCH_GAP)
            painter.setBrush(value)
            painter.drawRoundedRect(QRect(x, top + 2, SWATCH_SIDE, SWATCH_SIDE), 2, 2)

        engine = entry.mode if entry.mode in ENGINE_ACCENTS else "dither"
        font = QFont(painter.font())
        font.setPixelSize(10)
        font.setWeight(QFont.Weight.DemiBold)
        painter.setFont(font)
        painter.setPen(QColor(ENGINE_ACCENTS[engine]))
        label = QRect(card.left(), top, card.width() - 3, SWATCH_SIDE + 4)
        painter.drawText(
            label, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            tr(entry.mode.capitalize()),
        )


class LooksListView(QListView):
    """A list view that reports Enter as an activation without the double-click path."""

    enter_pressed = Signal(QModelIndex)

    def keyPressEvent(self, event) -> None:  # noqa: N802 (Qt signature)
        """Emit enter_pressed on Return or Enter, and never eat a bare L.

        QListView consumes plain letters for its internal incremental search, which
        would swallow the L shortcut after a click on a card. Ignoring the event lets
        it climb to the main window, which toggles the drawer.
        """
        if (
            event.key() == Qt.Key.Key_L
            and event.modifiers() == Qt.KeyboardModifier.NoModifier
        ):
            event.ignore()
            return
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            index = self.currentIndex()
            if index.isValid():
                self.enter_pressed.emit(index)
                event.accept()
                return
        super().keyPressEvent(event)


class LooksDrawer(QFrame):
    """The 280 px left drawer: search, family chips, card grid and inline save."""

    look_activated = Signal(object)
    collapse_requested = Signal()
    save_requested = Signal(str)
    update_requested = Signal(object)
    rename_requested = Signal(object)
    duplicate_requested = Signal(object)
    delete_requested = Signal(object)

    def __init__(self, parent: QWidget | None = None) -> None:
        """Build the drawer, its model/proxy/view and its thumbnail service."""
        super().__init__(parent)
        self.setObjectName("looks_drawer")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFixedWidth(DRAWER_WIDTH)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)

        self._source_revision: int | None = None
        self._source_dpr = 1.0
        self.service = LookThumbnailService(self)
        self.service.thumbnail_ready.connect(self._on_thumbnail_ready)
        self.service.thumbnail_failed.connect(self._on_thumbnail_failed)
        self.model = LooksListModel(self)
        self.proxy = LooksFilterProxy(self)
        self.proxy.setSourceModel(self.model)
        self.delegate = LookCardDelegate(self)
        self._prefetch_timer = QTimer(self)
        self._prefetch_timer.setSingleShot(True)
        self._prefetch_timer.timeout.connect(self._request_all)

        self._build_ui()
        self._connect_view()

    # --- construction ---------------------------------------------------------------

    def _build_ui(self) -> None:
        """Lay out the header, the search, the chips, the grid and the inline save."""
        layout = QVBoxLayout(self)
        # The list spans the full drawer width so two 124 px cards and their 8 px gap fit
        # next to the scrollbar. The header, the search and the chips keep their own inset.
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        head = QVBoxLayout()
        head.setContentsMargins(12, 12, 12, 0)
        head.setSpacing(10)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(6)
        self.title_label = QLabel(tr("LOOKS"), self)
        self.title_label.setObjectName("looks_drawer_title")
        header.addWidget(self.title_label, 1)
        self.collapse_button = QToolButton(self)
        self.collapse_button.setObjectName("looks_drawer_collapse")
        self.collapse_button.setText("‹")
        self.collapse_button.setToolTip(tr("Hide Looks (L)"))
        self.collapse_button.clicked.connect(self.collapse_requested)
        header.addWidget(self.collapse_button)
        head.addLayout(header)

        self.search_edit = QLineEdit(self)
        self.search_edit.setObjectName("looks_search")
        self.search_edit.setPlaceholderText(tr("Search looks…"))
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self._on_search_changed)
        head.addWidget(self.search_edit)

        head.addLayout(self._build_family_chips())
        layout.addLayout(head)

        self.list_view = LooksListView(self)
        self.list_view.setObjectName("looks_list")
        self.list_view.setModel(self.proxy)
        self.list_view.setItemDelegate(self.delegate)
        self.list_view.setViewMode(QListView.ViewMode.IconMode)
        self.list_view.setResizeMode(QListView.ResizeMode.Adjust)
        self.list_view.setMovement(QListView.Movement.Static)
        self.list_view.setFlow(QListView.Flow.LeftToRight)
        self.list_view.setWrapping(True)
        self.list_view.setUniformItemSizes(True)
        self.list_view.setSpacing(8)
        self.list_view.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.list_view.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.list_view.setVerticalScrollMode(
            QAbstractItemView.ScrollMode.ScrollPerPixel
        )
        self.list_view.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.list_view.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        # A 4 px scrollbar keeps the viewport wide enough for two 124 px cards. The QSS
        # cannot target it as a descendant of the view, so the rule is scoped by property.
        self.list_view.verticalScrollBar().setProperty("looks_scroll", True)
        self.list_view.setMouseTracking(True)
        self.list_view.viewport().setAttribute(
            Qt.WidgetAttribute.WA_Hover, True
        )
        self.list_view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        layout.addWidget(self.list_view, 1)

        layout.addLayout(self._build_save_footer())

    def _build_family_chips(self) -> QGridLayout:
        """Return the two compact rows of exclusive family chips."""
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(4)
        grid.setVerticalSpacing(4)
        self.family_buttons: dict[str, QPushButton] = {}
        self._family_group = QButtonGroup(self)
        self._family_group.setExclusive(True)
        for position, (family, label) in enumerate(FAMILY_LABELS):
            button = QPushButton(tr(label), self)
            button.setObjectName("looks_family_chip")
            button.setCheckable(True)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setSizePolicy(
                QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed
            )
            button.clicked.connect(
                lambda _checked=False, name=family: self.set_family(name)
            )
            self._family_group.addButton(button)
            row, column = divmod(position, 4)
            grid.addWidget(button, row, column)
            self.family_buttons[family] = button
        self.family_buttons["all"].setChecked(True)
        return grid

    def _build_save_footer(self) -> QVBoxLayout:
        """Return the inline save block, with no modal anywhere."""
        footer = QVBoxLayout()
        footer.setContentsMargins(12, 0, 12, 12)
        footer.setSpacing(6)
        self.save_toggle = QPushButton(tr("+ Save current look"), self)
        self.save_toggle.setObjectName("looks_save_toggle")
        self.save_toggle.clicked.connect(self._toggle_save_form)
        footer.addWidget(self.save_toggle)

        self.save_form = QWidget(self)
        self.save_form.setObjectName("looks_save_form")
        row = QHBoxLayout(self.save_form)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)
        self.save_name_edit = QLineEdit(self.save_form)
        self.save_name_edit.setObjectName("looks_save_name")
        self.save_name_edit.setPlaceholderText(tr("Look name"))
        self.save_name_edit.returnPressed.connect(self._commit_save)
        row.addWidget(self.save_name_edit, 1)
        self.save_button = QPushButton(tr("Save"), self.save_form)
        self.save_button.setObjectName("looks_save_confirm")
        self.save_button.clicked.connect(self._commit_save)
        row.addWidget(self.save_button)
        self.save_cancel = QToolButton(self.save_form)
        self.save_cancel.setObjectName("looks_save_cancel")
        self.save_cancel.setText("×")
        self.save_cancel.setToolTip(tr("Cancel"))
        self.save_cancel.clicked.connect(self._close_save_form)
        row.addWidget(self.save_cancel)
        self.save_form.setVisible(False)
        footer.addWidget(self.save_form)
        return footer

    def _connect_view(self) -> None:
        """Wire clicks, Enter, scroll, context menu and thumbnail delivery."""
        self.list_view.clicked.connect(self._activate_index)
        self.list_view.enter_pressed.connect(self._activate_index)
        self.list_view.verticalScrollBar().valueChanged.connect(
            self._on_scrolled
        )
        self.list_view.customContextMenuRequested.connect(self._open_context_menu)

    # --- catalogue ------------------------------------------------------------------

    def set_looks(self, entries: list[LookEntry]) -> None:
        """Install the whole catalogue, then reload the visible thumbnails."""
        self.model.set_entries(entries)
        self._sync_family_buttons()
        self._request_visible()
        self._start_prefetch()

    def entries(self) -> list[LookEntry]:
        """Return the catalogue currently installed in the drawer."""
        return self.model.entries()

    def set_active_look(self, look_id: str | None) -> None:
        """Mark one look as active; the delegate paints its accent border."""
        self.delegate.active_look_id = look_id
        self.list_view.viewport().update()

    def set_family(self, family: str) -> None:
        """Select one family chip and refilter the grid."""
        wanted = family if family in LOOK_FAMILIES else "all"
        self.proxy.set_family(wanted)
        self._sync_family_buttons()
        self._request_visible()
        self._start_prefetch()

    def set_query(self, query: str) -> None:
        """Filter the grid by a folded, alias-aware search."""
        self.proxy.set_query(query)
        self._request_visible()
        self._start_prefetch()

    def _on_search_changed(self, text: str) -> None:
        """Forward the line edit without knowing anything about the model."""
        self.set_query(text)

    def _sync_family_buttons(self) -> None:
        """Check exactly the chip of the active family."""
        family = self.proxy.family()
        for name, button in self.family_buttons.items():
            button.blockSignals(True)
            button.setChecked(name == family)
            button.blockSignals(False)

    def set_source(
        self, image: np.ndarray | None, revision: int, dpr: float = 1.0,
    ) -> None:
        """Install the document source; an unchanged revision is a no-op."""
        dpr = float(dpr)
        revision = int(revision)
        if self._source_revision == revision and abs(self._source_dpr - dpr) < 1e-6:
            return
        self._source_revision = revision
        self._source_dpr = dpr
        self.service.set_source(image, revision, dpr)
        self.model.clear_pixmaps()
        self._request_visible()
        self._start_prefetch()

    def _on_thumbnail_ready(
        self, look_id: str, _generation: int, image: object, swatches: object,
    ) -> None:
        """Turn the worker's QImage into a GUI-thread QPixmap and repaint its row."""
        pixmap = QPixmap.fromImage(image) if image is not None else QPixmap()
        if not pixmap.isNull() and image is not None:
            # HiDPI: the worker rendered width * dpr pixels, so the pixmap carries
            # that ratio and the delegate's drawPixmap stays crisp on a dense screen.
            dpr = image.width() / THUMB_WIDTH
            if dpr > 0:
                pixmap.setDevicePixelRatio(dpr)
        found = tuple(str(colour) for colour in swatches) if swatches else ()
        self.model.set_thumbnail(look_id, pixmap, found)

    def _on_thumbnail_failed(
        self, look_id: str, _generation: int, message: str,
    ) -> None:
        """Keep the flat placeholder and log the failure once."""
        LOGGER.debug("look %s has no thumbnail: %s", look_id, message)

    # --- thumbnail scheduling -------------------------------------------------------

    def _request_visible(self) -> None:
        """Request the cards inside the viewport at high priority."""
        if not self.isVisible() or self.proxy.rowCount() == 0:
            return
        viewport = self.list_view.viewport().rect()
        for row in range(self.proxy.rowCount()):
            index = self.proxy.index(row, 0)
            rect = self.list_view.visualRect(index)
            if rect.isValid() and rect.intersects(viewport):
                entry = self.proxy.entry(row)
                if entry is not None:
                    self.service.request(entry, VISIBLE_PRIORITY)

    def _request_all(self) -> None:
        """Request the remaining cards at normal priority, once the drawer is idle."""
        if not self.isVisible():
            return
        for row in range(self.proxy.rowCount()):
            entry = self.proxy.entry(row)
            if entry is not None:
                self.service.request(entry, NORMAL_PRIORITY)

    def _start_prefetch(self) -> None:
        """Schedule the background pass so the visible cards always win."""
        if self.isVisible():
            self._prefetch_timer.start(PREFETCH_DELAY_MS)

    def _on_scrolled(self, _value: int) -> None:
        """New rows entered the viewport: ask for them immediately."""
        self._request_visible()

    def showEvent(self, event) -> None:  # noqa: N802 (Qt signature)
        """Request the visible cards the first time the drawer really appears."""
        super().showEvent(event)
        self._request_visible()
        self._start_prefetch()

    # --- activation and navigation --------------------------------------------------

    def _activate_index(self, index: QModelIndex) -> None:
        """Emit the entry behind one proxy index, if there is one."""
        if not index.isValid():
            return
        entry = self.proxy.entry(index.row())
        if entry is not None:
            self.look_activated.emit(entry)

    def activate_entry(self, entry: LookEntry) -> None:
        """Emit one entry directly, for a caller that already holds it."""
        self.look_activated.emit(entry)

    def select_next(self) -> None:
        """Move the selection one card forward, wrapping at the end."""
        self._step(1)

    def select_previous(self) -> None:
        """Move the selection one card backward, wrapping at the start."""
        self._step(-1)

    def _step(self, delta: int) -> None:
        """Step the current proxy selection by delta, wrapping both ways."""
        count = self.proxy.rowCount()
        if count == 0:
            return
        current = self.list_view.currentIndex()
        row = current.row() if current.isValid() else -delta
        target = (row + delta) % count
        index = self.proxy.index(target, 0)
        self.list_view.setCurrentIndex(index)
        self.list_view.scrollTo(index)

    # --- context menu ---------------------------------------------------------------

    def _open_context_menu(self, position: QPoint) -> None:
        """Offer the CRUD actions that match the clicked entry."""
        index = self.list_view.indexAt(position)
        if not index.isValid():
            return
        entry = self.proxy.entry(index.row())
        if entry is None:
            return
        menu = QMenu(self)
        # The menu is short-lived and exec() blocks: delete it on close instead of
        # leaking one QMenu per right-click.
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        if entry.readonly:
            action = menu.addAction(tr("Duplicate to Mine"))
            action.triggered.connect(
                lambda _checked=False, item=entry: self.duplicate_requested.emit(item)
            )
        else:
            for label, signal in (
                ("Update with current settings", self.update_requested),
                ("Rename…", self.rename_requested),
                ("Duplicate", self.duplicate_requested),
                ("Delete…", self.delete_requested),
            ):
                action = menu.addAction(tr(label))
                action.triggered.connect(
                    lambda _checked=False, item=entry, emitted=signal: emitted.emit(item)
                )
        menu.exec(self.list_view.viewport().mapToGlobal(position))

    # --- inline save ----------------------------------------------------------------

    def open_save_inline(self, suggested_name: str = "") -> None:
        """Show the inline name field, prefilled with suggested_name."""
        self.save_form.setVisible(True)
        self.save_toggle.setVisible(False)
        self.save_name_edit.setText(str(suggested_name))
        self.save_name_edit.setFocus(Qt.FocusReason.OtherFocusReason)
        self.save_name_edit.selectAll()

    def _toggle_save_form(self) -> None:
        """Open an empty inline form, or fold it back when it is already open."""
        if self.save_form.isVisible():
            self._close_save_form()
        else:
            self.open_save_inline()

    def _close_save_form(self) -> None:
        """Fold the inline form and restore the toggle button."""
        self.save_form.setVisible(False)
        self.save_toggle.setVisible(True)

    def _commit_save(self) -> None:
        """Emit the typed name; an empty name simply keeps the form open."""
        name = self.save_name_edit.text().strip()
        if not name:
            self.save_name_edit.setFocus(Qt.FocusReason.OtherFocusReason)
            return
        self.save_requested.emit(name)
        self.save_name_edit.clear()
        self._close_save_form()

    # --- lifecycle ------------------------------------------------------------------

    def shutdown(self) -> None:
        """Stop the prefetch timer and join the thumbnail pool without a Qt warning."""
        self._prefetch_timer.stop()
        self.service.shutdown()


__all__ = [
    "CARD_HEIGHT",
    "CARD_WIDTH",
    "DRAWER_WIDTH",
    "ENTRY_ROLE",
    "LooksDrawer",
    "LooksFilterProxy",
    "LooksListModel",
    "LooksListView",
    "LookCardDelegate",
    "SWATCHES_ROLE",
    "THUMB_ROLE",
]
