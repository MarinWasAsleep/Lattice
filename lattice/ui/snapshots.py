"""In-memory session snapshots: bounded store and compact thumbnail panel."""

from __future__ import annotations

import copy
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import numpy as np
from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QImage, QPixmap
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QListView,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from lattice.pipeline import PipelineSpec

DEFAULT_MAX_SNAPSHOTS = 24
THUMB_WIDTH = 72
THUMB_HEIGHT = 54
THUMB_PLACEHOLDER = QColor(44, 44, 44)


def _identity_tr(text: str, **kwargs: object) -> str:
    """Fallback translator formatting kwargs without external i18n."""
    return text.format(**kwargs) if kwargs else text


def _clone_thumbnail(thumbnail: QImage | np.ndarray | None) -> QImage | np.ndarray | None:
    """Return a defensive copy of a QImage or numpy thumbnail."""
    if thumbnail is None:
        return None
    if isinstance(thumbnail, QImage):
        return thumbnail.copy()
    return np.array(thumbnail, copy=True)


def to_thumbnail_qimage(
    image: QImage | np.ndarray | None,
    width: int = THUMB_WIDTH,
    height: int = THUMB_HEIGHT,
) -> QImage:
    """Convert an RGB8/float array or QImage into a compact copied thumbnail QImage."""
    if image is None:
        blank = QImage(width, height, QImage.Format.Format_RGB888)
        blank.fill(THUMB_PLACEHOLDER)
        return blank
    if isinstance(image, QImage):
        if image.isNull():
            return to_thumbnail_qimage(None, width, height)
        return image.scaled(
            width,
            height,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.FastTransformation,
        ).copy()
    arr = np.asarray(image)
    if arr.ndim != 3 or arr.shape[2] != 3 or arr.shape[0] <= 0 or arr.shape[1] <= 0:
        return to_thumbnail_qimage(None, width, height)
    if arr.dtype != np.uint8:
        arr = np.clip(np.rint(arr.astype(np.float32) * 255.0), 0.0, 255.0).astype(np.uint8)
    rgb = np.ascontiguousarray(arr, dtype=np.uint8)
    h, w = rgb.shape[:2]
    qimg = QImage(rgb.data, w, h, w * 3, QImage.Format.Format_RGB888).copy()
    return qimg.scaled(
        width,
        height,
        Qt.AspectRatioMode.KeepAspectRatio,
        Qt.TransformationMode.FastTransformation,
    ).copy()


@dataclass
class SnapshotItem:
    """One in-memory session snapshot with its copied PipelineSpec and thumbnail."""

    id: int
    label: str
    spec: PipelineSpec
    thumbnail: QImage | np.ndarray | None = None
    created_at: datetime = field(default_factory=datetime.now)
    metadata: dict[str, Any] = field(default_factory=dict)


class SnapshotStore:
    """Bounded in-memory list of session snapshots (newest appended, oldest evicted)."""

    def __init__(self, max_items: int = DEFAULT_MAX_SNAPSHOTS) -> None:
        if max_items < 1:
            raise ValueError(f"max_items must be >= 1, got {max_items}")
        self.max_items = int(max_items)
        self._next_id = 1
        self._items: list[SnapshotItem] = []

    def next_id(self) -> int:
        """Return the integer id that will be assigned to the next added snapshot."""
        return self._next_id

    def next_label(self) -> str:
        """Return the default label that will be assigned to the next added snapshot."""
        return f"Snapshot {self._next_id}"

    def add(
        self,
        spec: PipelineSpec,
        thumbnail: QImage | np.ndarray | None = None,
        *,
        label: str | None = None,
        metadata: dict[str, Any] | None = None,
        created_at: datetime | None = None,
    ) -> SnapshotItem:
        """Store a deep copy of spec and thumbnail, evicting the oldest if at capacity."""
        snap_id = self._next_id
        self._next_id += 1
        entry = SnapshotItem(
            id=snap_id,
            label=label if label is not None else f"Snapshot {snap_id}",
            spec=copy.deepcopy(spec),
            thumbnail=_clone_thumbnail(thumbnail),
            created_at=created_at if created_at is not None else datetime.now(),
            metadata=copy.deepcopy(metadata) if metadata is not None else {},
        )
        self._items.append(entry)
        excess = len(self._items) - self.max_items
        if excess > 0:
            del self._items[:excess]
        return self._clone_item(entry)

    def items(self) -> list[SnapshotItem]:
        """Return defensive copies of all stored snapshots, oldest to newest."""
        return [self._clone_item(entry) for entry in self._items]

    def get(self, snapshot_id: int) -> SnapshotItem | None:
        """Return a defensive copy of the snapshot with snapshot_id, or None."""
        for entry in self._items:
            if entry.id == snapshot_id:
                return self._clone_item(entry)
        return None

    def remove(self, snapshot_id: int) -> bool:
        """Remove the snapshot with snapshot_id; return True if it was present."""
        for index, entry in enumerate(self._items):
            if entry.id == snapshot_id:
                del self._items[index]
                return True
        return False

    def clear(self) -> None:
        """Drop all snapshots from memory."""
        self._items.clear()

    def __len__(self) -> int:
        """Return the number of snapshots currently stored."""
        return len(self._items)

    @staticmethod
    def _clone_item(entry: SnapshotItem) -> SnapshotItem:
        return SnapshotItem(
            id=entry.id,
            label=entry.label,
            spec=copy.deepcopy(entry.spec),
            thumbnail=_clone_thumbnail(entry.thumbnail),
            created_at=entry.created_at,
            metadata=copy.deepcopy(entry.metadata),
        )


class SnapshotPanel(QWidget):
    """Compact panel displaying clickable session snapshots for one-click restoration."""

    snapshot_requested = Signal()
    snapshot_selected = Signal(int)
    snapshot_removed = Signal(int)
    cleared = Signal()

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        store: SnapshotStore | None = None,
        tr: Callable[..., str] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("snapshot_panel")
        self.store = store if store is not None else SnapshotStore()
        self._tr = tr if tr is not None else _identity_tr

        self.take_button = QPushButton(self._tr("Take snapshot"), self)
        self.take_button.setObjectName("snapshot_take_button")
        self.delete_button = QPushButton(self._tr("Delete"), self)
        self.delete_button.setObjectName("snapshot_delete_button")
        self.clear_button = QPushButton(self._tr("Clear"), self)
        self.clear_button.setObjectName("snapshot_clear_button")
        self.count_label = QLabel(self)
        self.count_label.setObjectName("snapshot_count_label")

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(6)
        header.addWidget(self.take_button)
        header.addWidget(self.delete_button)
        header.addWidget(self.clear_button)
        header.addStretch(1)
        header.addWidget(self.count_label)

        self.list_widget = QListWidget(self)
        self.list_widget.setObjectName("snapshot_list")
        self.list_widget.setViewMode(QListView.ViewMode.IconMode)
        self.list_widget.setFlow(QListView.Flow.LeftToRight)
        self.list_widget.setWrapping(False)
        self.list_widget.setResizeMode(QListView.ResizeMode.Adjust)
        self.list_widget.setMovement(QListView.Movement.Static)
        self.list_widget.setIconSize(QSize(THUMB_WIDTH, THUMB_HEIGHT))
        self.list_widget.setGridSize(QSize(THUMB_WIDTH + 18, THUMB_HEIGHT + 24))
        self.list_widget.setMinimumHeight(THUMB_HEIGHT + 34)
        self.list_widget.setMaximumHeight(THUMB_HEIGHT + 56)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(6)
        layout.addLayout(header)
        layout.addWidget(self.list_widget)

        self.take_button.clicked.connect(self.snapshot_requested.emit)
        self.delete_button.clicked.connect(self.delete_selected)
        self.clear_button.clicked.connect(self.clear_snapshots)
        self.list_widget.itemClicked.connect(self._on_item_clicked)
        self.list_widget.currentRowChanged.connect(lambda _row: self._update_buttons())
        self.refresh()

    def count(self) -> int:
        """Return the number of snapshots currently in the store."""
        return len(self.store)

    def add_snapshot(
        self,
        spec: PipelineSpec,
        thumbnail: QImage | np.ndarray | None = None,
        *,
        label: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> SnapshotItem:
        """Capture a snapshot into the store and refresh the thumbnail list."""
        resolved_label = (
            label if label is not None else self._tr("Snapshot {n}", n=self.store.next_id())
        )
        thumb = to_thumbnail_qimage(thumbnail)
        item = self.store.add(spec, thumb, label=resolved_label, metadata=metadata)
        self.refresh()
        if self.list_widget.count() > 0:
            self.list_widget.setCurrentRow(self.list_widget.count() - 1)
        return item

    def remove_snapshot(self, snapshot_id: int) -> bool:
        """Delete one snapshot by id and refresh the list."""
        removed = self.store.remove(snapshot_id)
        if removed:
            self.refresh()
            self.snapshot_removed.emit(snapshot_id)
        return removed

    def delete_selected(self) -> bool:
        """Remove the currently selected snapshot, if any."""
        current = self.list_widget.currentItem()
        if current is None:
            return False
        snap_id = current.data(Qt.ItemDataRole.UserRole)
        if snap_id is None:
            return False
        return self.remove_snapshot(int(snap_id))

    def clear_snapshots(self) -> None:
        """Clear every snapshot from the store and the list widget."""
        if not len(self.store):
            return
        self.store.clear()
        self.refresh()
        self.cleared.emit()

    def refresh(self) -> None:
        """Rebuild the QListWidget items from the underlying SnapshotStore."""
        self.list_widget.clear()
        for entry in self.store.items():
            thumb = to_thumbnail_qimage(entry.thumbnail)
            widget_item = QListWidgetItem(QIcon(QPixmap.fromImage(thumb)), entry.label)
            widget_item.setData(Qt.ItemDataRole.UserRole, entry.id)
            stamp = entry.created_at.strftime("%H:%M:%S")
            widget_item.setToolTip(f"{entry.label} ({stamp})")
            self.list_widget.addItem(widget_item)
        self.count_label.setText(f"{len(self.store)}/{self.store.max_items}")
        self._update_buttons()

    def _on_item_clicked(self, item: QListWidgetItem) -> None:
        """Emit snapshot_selected for one-click restoration."""
        snap_id = item.data(Qt.ItemDataRole.UserRole)
        if snap_id is not None:
            self.snapshot_selected.emit(int(snap_id))
        self._update_buttons()

    def _update_buttons(self) -> None:
        """Enable Delete and Clear only when applicable."""
        has_items = len(self.store) > 0
        self.clear_button.setEnabled(has_items)
        self.delete_button.setEnabled(self.list_widget.currentItem() is not None)


__all__ = [
    "DEFAULT_MAX_SNAPSHOTS",
    "SnapshotItem",
    "SnapshotPanel",
    "SnapshotStore",
    "to_thumbnail_qimage",
]
