"""The unified Lattice studio: one canvas, one source, one pipeline for three base modes.

Lattice 1.0 showed three complete windows in three tabs. That kept every mode intact, but it
also kept three sources, three effect stacks and three undo histories, so a look could only
cross a tab boundary as a flattened image. The studio replaces that container with one
document:

* one source image (and its untouched original, for Bake and Restore);
* one :class:`PipelineSpec`, one effect stack, one seed controller, one undo stack;
* three *base modes* (Dither, Glyph and Glitch) that change how the image is drawn,
  never what the image is;
* one post-effect stack, shared by all three and applied by
  :func:`lattice.ui.studio_worker.render_studio_rgb8`;
* Bake, which commits the current full-resolution render into the source.

The mode windows in ``lattice/modes`` still exist and are still buildable, because the CLI and
their standalone suites are contracts. The studio imports their panels rather than rewriting
them.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import warnings
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from PySide6.QtCore import QByteArray, QSettings, Qt, QThread, Signal
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QCloseEvent,
    QColor,
    QDragEnterEvent,
    QDropEvent,
    QImage,
    QKeySequence,
    QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QDockWidget,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QTabWidget,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

import lattice.dither  # noqa: F401  (registers every algorithm)
import lattice.effects  # noqa: F401  (registers every effect)
import lattice.renderers  # noqa: F401  (registers every renderer)
from lattice import APP_NAME, __version__
from lattice.i18n import SUPPORTED_LANGUAGES, current_language, save_language, tr
from lattice.modes.dither.preprocess import descreen, detect_grid, snap_to_grid
from lattice.modes.dither.ui.algorithm_panel import AlgorithmPanel
from lattice.modes.dither.ui.main_window import DITHER_STYLES, FAMILY_STYLES
from lattice.modes.dither.ui.palette_panel import PalettePanel as DitherPalettePanel
from lattice.modes.dither.ui.param_form import ParamForm
from lattice.modes.glitch import presets as glitch_presets
from lattice.modes.glitch.effect_rows import EffectRows
from lattice.modes.glitch.effects_panel import EffectsPanel as GlitchEffectsPanel
from lattice.modes.glitch.mask_panel import MaskPanel
from lattice.modes.glitch.seed_panel import SeedPanel
from lattice.modes.glitch.stack import EffectSlot, EffectStack
from lattice.modes.glyph.document import format_of, load_image, write_render
from lattice.modes.glyph.window import GLYPH_STYLES, RENDERER_NAMES
from lattice.palettes.extract import active_rgb_pixels, extract_palette
from lattice.palettes.io import hex_list
from lattice.pipeline import PaletteSpec, PipelineSpec
from lattice.preset import from_pipeline_spec, to_pipeline_spec
from lattice.preset import load_preset as load_v3_preset
from lattice.preset import to_json as preset_to_json
from lattice.presets import load_preset as load_legacy_preset
from lattice.registry import get_algorithm, get_effect, list_algorithms, starter_params
from lattice.renderers import list_renderers
from lattice.renderers.fonts import default_mono_font, list_system_fonts
from lattice.renderers.options import defaults_for, specs_for
from lattice.seed import SeedController
from lattice.types import RGB8, RGBA8, Image
from lattice.ui import (
    EmptyState,
    PresetIndicator,
    PreviewResult,
    oversize_message,
    preview_proxy,
    run_export_dialog,
)
from lattice.ui.actions import dropped_images
from lattice.ui.canvas import PreviewCanvas
from lattice.ui.color_wheel import ColorWheelPopover, normalize_hex
from lattice.ui.effect_picker import EffectPickerPopover
from lattice.ui.geometry import WINDOW_MIN_HEIGHT
from lattice.ui.glyph_browser import GlyphBrowser, load_catalogue, render_ramp_preview
from lattice.ui.inspector import (
    MODE_COLORS,
    BottomBar,
    Inspector,
    IntSlider,
    StepCombo,
    SwatchStrip,
    Switch,
    dock_inspector,
    labelled,
    linear,
    midtones,
    palette_colors,
    switch_for,
)
from lattice.ui.looks_catalog import (
    LookEntry,
    delete_user_look,
    duplicate_user_look,
    load_all_looks,
    rename_user_look,
    save_user_look,
    update_user_look,
    user_looks_dir,
)
from lattice.ui.looks_drawer import LooksDrawer
from lattice.ui.mutate import (
    GLYPH_RENDERERS,
    mutate_dither,
    mutate_glitch,
    mutate_glyph,
    randomize_dither,
    randomize_glitch,
    randomize_glyph,
)
from lattice.ui.renderer_panel import RendererPanel
from lattice.ui.screen import clamp_to_area
from lattice.ui.snapshots import SnapshotItem, SnapshotPanel
from lattice.ui.studio_controls import StudioModeBar
from lattice.ui.studio_worker import (
    StudioRenderContext,
    StudioWorker,
    render_studio_rgb8,
)
from lattice.ui.undo import UndoStack
from lattice.ui.worker import MAX_SOURCE_SIDE

LOGGER = logging.getLogger(__name__)

SETTINGS_NAME = "Lattice"
GEOMETRY_KEY = "window/geometry"
FULLSCREEN_KEY = "window/fullscreen"
MODE_KEY = "window/mode"
STATUS_MS = 5000
WORKER_STOP_MS = 5000
# Below this width the left drawer and the right inspector dock exclude each other, which
# is what a tiled Hyprland layout needs; above it they sit side by side.
NARROW_STUDIO_WIDTH = 1200
MIN_GRID_CONFIDENCE = 0.5
IMAGE_FILTER = "Images (*.png *.jpg *.jpeg *.bmp *.tif *.tiff *.webp);;All files (*)"
PRESET_FILTER = "Presets (*.json);;All files (*)"
TEXT_FILTER = "Text export (*.txt *.ansi *.html);;All files (*)"
EMPTY_TEXT = "Open an image, or drop one here, to start."
GRID_FOUND = "Grid: {cell_w}×{cell_h} px, confidence {confidence:.2f}"
GRID_MISSING = "No grid found (confidence {confidence:.2f}); the source is left untouched"
DITHER_DEFAULT_ALGORITHM = "floyd_steinberg"
DITHER_DEFAULT_PALETTE = "bw"
GLYPH_DEFAULT_RENDERER = "glyph_ramp"
GLYPH_DEFAULT_PALETTE = "gameboy"
GLYPH_DEFAULT_RAMP = "@%#*+=-:. "
GLYPH_LOOK_PALETTE = "pico8"
GLYPH_FG = "#EDEDED"
GLYPH_BG = "#0B0B0C"
# Renderers that honour the mono / fg_colour switch and an ink colour.
GLYPH_COLOUR_RENDERERS = frozenset({
    "glyph_ramp", "glyph_shape", "braille", "quadrant", "sextant", "half_block",
})
GLYPH_FONT_RENDERERS = frozenset({"glyph_ramp", "glyph_shape", "text"})
GLYPH_CATALOGUE_RENDERER = "glyph_ramp"
DITHER_RENDERERS: tuple[tuple[str, str], ...] = (
    ("Pixel", "pixel"),
    ("Placed", "placed"),
    ("Stroke", "stroke"),
    ("Plotter", "plotter"),
)
PREVIEW_CELL = (8, 18)

MODES: tuple[str, ...] = ("dither", "glyph", "glitch")
MODE_LABELS = {"dither": "Dither", "glyph": "Glyph", "glitch": "Glitch"}
TONE = linear(-1.0, 1.0)
PERCENT = linear(0.0, 1.0, 0, 100)
_MIDTONES = midtones()


def mode_title(mode: str) -> str:
    """Return the human name of one base mode."""
    return MODE_LABELS[mode]


def build_mode_window(mode: str, parent: QWidget | None = None) -> QMainWindow:
    """Return the standalone main window of one mode, built on demand.

    Kept for the CLI-adjacent entry points and the standalone test suites; the unified studio
    no longer embeds these windows.
    """
    import importlib

    if mode == "dither":
        module = importlib.import_module("lattice.modes.dither.ui.main_window")
        return module.MainWindow(parent)
    module = importlib.import_module(f"lattice.modes.{mode}.window")
    return module.MainWindow(parent)


def _default_glyph_look() -> dict:
    """Return the Script Slayer default style: dark canvas, light ink, matched glyphs."""
    style = dict(defaults_for(GLYPH_DEFAULT_RENDERER))
    try:
        font = default_mono_font()
    except OSError:  # pragma: no cover - depends on the machine's font directories
        font = None
    style.update({
        "ramp": GLYPH_DEFAULT_RAMP,
        "font": font or None,
        "fg": GLYPH_FG,
        "bg": GLYPH_BG,
        "mode": "fg_colour",
        "brightness_matched": True,
        "edges": False,
        "edge_threshold": 0.25,
    })
    return style


def _glyph_palette(palette: PaletteSpec | None) -> PaletteSpec:
    """Return the palette Glyph opens with: pico8 unless the user already chose another."""
    if palette is not None and palette.source != "builtin":
        return copy.deepcopy(palette)
    if palette is not None and palette.name not in ("", "bw"):
        return copy.deepcopy(palette)
    return PaletteSpec(source="builtin", name=GLYPH_LOOK_PALETTE)


def _spec_palette_colors(palette: PaletteSpec | None) -> list[str]:
    """Return the colours a palette currently shows, extracted ones included."""
    if palette is not None and palette.source in ("custom", "extracted") and palette.colors:
        return [str(color) for color in palette.colors]
    return palette_colors(palette)


def _rgb8_pixmap(rgb8: RGB8) -> QPixmap:
    """Return a QPixmap holding a private copy of a uint8 RGB array."""
    data = np.ascontiguousarray(rgb8, dtype=np.uint8)
    height, width = int(data.shape[0]), int(data.shape[1])
    image = QImage(
        data.data, width, height, int(data.strides[0]), QImage.Format.Format_RGB888
    ).copy()
    return QPixmap.fromImage(image)


def _mode_for_spec(spec: PipelineSpec) -> str:
    """Return the base mode a loaded spec asks for: continuous, glyph, otherwise dither."""
    if spec.algorithm_id is None and spec.palette is None:
        return "glitch"
    if spec.renderer in GLYPH_RENDERERS:
        return "glyph"
    return "dither"


def _stack_from_spec(spec: PipelineSpec) -> EffectStack:
    """Return a stack holding the spec's post-effects, with no mask assigned."""
    return EffectStack([EffectSlot(copy.deepcopy(inst), None) for inst in spec.post_effects])


def _preset_locked_streams(preset) -> dict[int, int]:
    """Return the per-slot stream seeds a v3 preset froze, keyed by stack position."""
    locked: dict[int, int] = {}
    post = [entry for entry in preset.effects if entry.get("stage", "post") != "pre"]
    for position, entry in enumerate(post):
        if "seed" not in entry:
            continue
        value = entry["seed"]
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"effect stream seed must be an integer, got {value!r}")
        locked[position] = value
    return locked


def _validate_effects(spec: PipelineSpec) -> None:
    """Refuse a preset naming an effect this build does not register, before adopting it."""
    for instance in (*spec.pre_effects, *spec.post_effects):
        try:
            get_effect(instance.effect_id)
        except KeyError:
            raise ValueError(f"unknown effect {instance.effect_id!r}") from None


@dataclass(frozen=True, eq=False)
class _ImageSnapshot:
    """A shared, read-only reference to one image plane and the revision it belongs to.

    The document never mutates a plane in place: open, receive and Bake each install a
    fresh contiguous array, and a mask plane is copied the moment its content changes.
    A snapshot can therefore be shared by every history entry, and its deep copy returns
    itself, so a fifty-entry undo history holds fifty small holders, never fifty copies of
    a 4K source. Equality is the revision, which is what makes history coalescing cheap.
    """

    array: Image | None = None
    revision: int = 0

    def __deepcopy__(self, memo: dict) -> _ImageSnapshot:
        """Return self: the holder is immutable and the array is never mutated in place."""
        return self

    def __eq__(self, other: object) -> bool:
        """Compare two snapshots by the revision of the plane they hold."""
        return isinstance(other, _ImageSnapshot) and self.revision == other.revision

    def __hash__(self) -> int:
        """Hash the revision, the only immutable identity a snapshot has."""
        return hash(self.revision)


@dataclass
class _StudioState:
    """One undoable studio state: the look, the shared stack, the seed and the images."""

    spec: PipelineSpec
    slots: list[EffectSlot]
    seed: int
    locked_streams: dict[int, int]
    mode: str
    source_snap: _ImageSnapshot = field(default_factory=_ImageSnapshot)
    original_snap: _ImageSnapshot = field(default_factory=_ImageSnapshot)
    masks: dict[str, _ImageSnapshot] = field(default_factory=dict)
    source_path: Path | None = field(default=None, compare=False)
    active_look_id: str | None = None
    active_look_name: str | None = None
    active_look_modified: bool = False


def _seed_controller(seed: int, locked_streams: dict[int, int]) -> SeedController:
    """Return a SeedController whose locked modules keep their exact recorded streams.

    ``SeedController.lock`` derives a stream from the current seed, which is wrong once a
    locked stream was frozen under an older seed: undoing after a reroll would quietly give
    the module a different stream. The recorded stream is therefore pinned on the
    controller, which stays the one source of truth for every lock the document has.
    """
    controller = SeedController(int(seed))
    # SeedController has no public pin, and seed.py is outside this lot's scope: its pinned
    # stream map is the one source of truth, so the recorded streams go straight into it.
    fixed = controller._fixed
    for module, stream in locked_streams.items():
        fixed[int(module)] = int(stream)
    return controller


def _plane_digest(array: Image) -> bytes:
    """Return a cheap content fingerprint of a mask plane, without copying it."""
    contiguous = np.ascontiguousarray(array, dtype=np.float32)
    return hashlib.blake2b(memoryview(contiguous).cast("B"), digest_size=8).digest()


class MainWindow(QMainWindow):
    """The unified studio window: one document, three base modes, one effect stack."""

    preview_requested = Signal(object)
    send_requested = Signal(object)
    get_requested = Signal()
    source_changed = Signal(object)
    context_changed = Signal(object)
    bake_requested = Signal(object, object)

    def __init__(self, parent: QWidget | None = None) -> None:
        """Build the canvas, inspector, bottom bar and helper thread."""
        super().__init__(parent)
        self.setWindowTitle(f"{APP_NAME} {__version__}")
        self.setMinimumHeight(WINDOW_MIN_HEIGHT)
        self._settings = QSettings(SETTINGS_NAME, SETTINGS_NAME)
        self._restoring_state = False
        self._applied_job = -1
        self._version_warned = False
        self._mutate_rng = np.random.default_rng()
        self._mode = "dither"
        self._dither_look: dict = {}
        self._glyph_look: dict = {}
        self.source: Image | None = None
        self.original_source: Image | None = None
        self.prepared_source: Image | None = None
        self._baking = False
        # Fingerprint of the document a bake was launched on: (source revision, spec
        # snapshot, render context signature). A result arriving for another document
        # is stale and must be dropped, never committed over the newer state.
        self._bake_token: tuple | None = None
        self.source_path: Path | None = None
        self.spec = PipelineSpec()
        self.effect_stack = EffectStack()
        self.controller = SeedController(self.spec.seed)
        # Monotonic counters: a snapshot only has to compare them, never the pixels, so a
        # history entry costs no copy of the source. The mask cache shares plane snapshots
        # between every capture taken while the masks did not change.
        self._source_revision = 0
        self._original_revision = 0
        self._mask_revision = 0
        self._masks_dirty = True
        self._mask_cache: dict[str, tuple[int, bytes, _ImageSnapshot]] = {}
        self.undo_stack: UndoStack[_StudioState] = UndoStack()
        self.worker: StudioWorker | None = None
        self.thread: QThread | None = None
        self.action_map: dict[str, QAction] = {}
        self._last_image: RGB8 | None = None
        self._glyph_preview_key: tuple[str, str, str, str] | None = None
        self._glyph_popovers: dict[str, ColorWheelPopover] = {}
        # The left drawer remembers the user's wish; in a narrow window the drawer and
        # the right inspector exclude each other and the narrow override wins.
        self._active_look_id: str | None = None
        self._active_look_name: str | None = None
        self._active_look_modified = False
        self._looks_open = True
        self._narrow_drawer_open = False
        self._was_wide: bool | None = None

        self.canvas = PreviewCanvas(self)
        self.canvas.mode_changed.connect(self._sync_mode_actions)
        self.empty = EmptyState(EMPTY_TEXT)
        self.stack = QStackedWidget(self)
        self.stack.addWidget(self.empty)
        self.stack.addWidget(self.canvas)
        self.stack.setCurrentWidget(self.empty)

        self.looks_drawer = LooksDrawer(self)
        self.looks_drawer.look_activated.connect(self._apply_look_entry)
        self.looks_drawer.collapse_requested.connect(self._close_looks_drawer)
        self.looks_drawer.save_requested.connect(self._save_current_look)
        self.looks_drawer.update_requested.connect(self._update_look_entry)
        self.looks_drawer.rename_requested.connect(self._rename_look_entry)
        self.looks_drawer.duplicate_requested.connect(self._duplicate_look_entry)
        self.looks_drawer.delete_requested.connect(self._delete_look_entry)
        self.looks_rail = QToolButton(self)
        self.looks_rail.setObjectName("looks_rail_button")
        self.looks_rail.setText("›")
        self.looks_rail.setToolTip(tr("Show Looks (L)"))
        self.looks_rail.setFixedWidth(24)
        self.looks_rail.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding
        )
        self.looks_rail.clicked.connect(self._open_looks_drawer)
        self.looks_rail.setVisible(False)

        self.central_container = QWidget(self)
        central_layout = QHBoxLayout(self.central_container)
        central_layout.setContentsMargins(0, 0, 0, 0)
        central_layout.setSpacing(0)
        central_layout.addWidget(self.looks_drawer)
        central_layout.addWidget(self.looks_rail)
        central_layout.addWidget(self.stack, 1)
        self.setCentralWidget(self.central_container)
        self.setAcceptDrops(True)

        self._build_actions()
        self._build_menus()
        self._build_dock()
        self._build_snapshots_dock()
        self._build_status_bar()
        self._start_worker()

        stored = self._settings.value(MODE_KEY, "dither")
        initial = str(stored) if str(stored) in MODES else "dither"
        if initial != "dither":
            self._apply_look(initial)
        self._mode = initial
        self._apply_mode_ui(initial)
        self._sync_all()
        self.undo_stack.reset(self._capture_state())
        self._update_undo_actions()
        self._update_bake_actions()
        self._reload_looks_catalogue()
        self._restore_window()
        self._on_resized()

    # --- actions and menus ---------------------------------------------------------

    def _add_action(
        self, key: str, text: str, slot: Callable[..., None],
        shortcut: QKeySequence | None = None, *, checkable: bool = False,
        tooltip: str | None = None,
        context: Qt.ShortcutContext = Qt.ShortcutContext.WindowShortcut,
    ) -> QAction:
        """Create one action, register it under key and connect it to slot."""
        action = QAction(text, self)
        action.setObjectName(key)
        if shortcut is not None:
            action.setShortcut(shortcut)
        if tooltip:
            action.setToolTip(tooltip)
        action.setCheckable(checkable)
        action.setShortcutContext(context)
        action.triggered.connect(slot)
        self.actions[key] = action
        self.addAction(action)
        return action

    def _build_actions(self) -> None:
        """Create every action, with the studio's clarified exploration labels."""
        std = QKeySequence.StandardKey
        self.actions: dict[str, QAction] = {}
        self._add_action("open_image", tr("Open image"), self.open_dialog, std.Open)
        self._add_action("export_image", tr("Export…"), self.export_dialog, std.Save)
        self._add_action("export_text", tr("Export text…"), self.export_text)
        self._add_action(
            "bake_source", tr("Bake to source"), self.request_bake,
            QKeySequence("Ctrl+B"),
            tooltip=tr("Commit the current full-resolution render into the source image"),
        )
        self._add_action(
            "restore_original", tr("Restore original"), self.restore_original_source,
            tooltip=tr("Bring back the image that was opened before any Bake"),
        )
        self._add_action("get_from_photocraft", tr("Get from PhotoCraft"), self.get_from_host)
        self._add_action("send_to_photocraft", tr("Send to PhotoCraft"), self.send_to_host)
        self._add_action("load_preset", tr("Load preset"), self.load_preset_dialog)
        self._add_action("save_preset", tr("Save preset"), self.save_preset_dialog)
        self._add_action(
            "undo", tr("Undo"), self.undo, QKeySequence("Ctrl+Z"),
            context=Qt.ShortcutContext.WidgetWithChildrenShortcut,
        )
        self._add_action(
            "redo", tr("Redo"), self.redo,
            QKeySequence("Ctrl+Shift+Z"),
            context=Qt.ShortcutContext.WidgetWithChildrenShortcut,
        )
        self.actions["redo"].setShortcuts(
            [QKeySequence("Ctrl+Shift+Z"), QKeySequence("Ctrl+Y")]
        )
        self._add_action(
            "toggle_split", tr("Toggle split"), self.toggle_split,
            QKeySequence("Shift+Space"),
            context=Qt.ShortcutContext.WidgetWithChildrenShortcut,
        )
        self._add_action(
            "randomize", tr("Randomize"), lambda _checked=False: self.randomize(),
            QKeySequence("Ctrl+Shift+M"),
            context=Qt.ShortcutContext.WidgetWithChildrenShortcut,
            tooltip=tr(
                "Generate a completely new combination of style, palette and effects "
                "(Ctrl+Shift+M)"
            ),
        )
        self._add_action(
            "mutate", tr("Vary"), lambda _checked=False: self.mutate(),
            QKeySequence("Ctrl+M"),
            context=Qt.ShortcutContext.WidgetWithChildrenShortcut,
            tooltip=tr("Subtly tweak the current settings around this look (Ctrl+M)"),
        )
        self._add_action(
            "reroll", tr("Reroll seed"), self.reroll, QKeySequence("R"),
            context=Qt.ShortcutContext.WidgetWithChildrenShortcut,
        )
        snapshots = self._add_action(
            "snapshots", tr("Snapshots"), self._on_snapshots_toggled,
            tooltip=tr("Show or hide the session snapshots"),
        )
        snapshots.setCheckable(True)
        looks = self._add_action(
            "toggle_looks", tr("Looks drawer"), self._on_looks_action,
            checkable=True, tooltip=tr("Show or hide the Looks drawer (L)"),
        )
        looks.setChecked(True)
        self._add_action("zoom_fit", tr("Zoom Fit"), self.canvas.zoom_fit)
        self._add_action("zoom_100", tr("100 %"), lambda: self.canvas.set_zoom(1.0))
        self._add_action("zoom_200", tr("200 %"), lambda: self.canvas.set_zoom(2.0))
        self._add_action("zoom_400", tr("400 %"), lambda: self.canvas.set_zoom(4.0))
        self.mode_group = QActionGroup(self)
        for key, text, mode in (
            ("mode_before", "Before", "before"),
            ("mode_after", "After", "after"),
            ("mode_split", "Split", "split"),
        ):
            action = self._add_action(
                key, tr(text), lambda _c=False, m=mode: self._on_mode(m), checkable=True
            )
            action.setChecked(mode == "after")
            self.mode_group.addAction(action)
        for key, text in (
            ("prepare_source", "Realign enlarged pixel art"),
            ("descreen", "Remove print dots"),
        ):
            action = self._add_action(key, tr(text), self._on_prepare_toggled, checkable=True)
            action.setChecked(False)
        self.fullscreen_action = self._add_action(
            "fullscreen", tr("Fullscreen"), self.toggle_fullscreen, QKeySequence("F11"),
            checkable=True,
        )
        self.leave_fullscreen = QAction(self)
        self.leave_fullscreen.setShortcut(QKeySequence("Esc"))
        self.leave_fullscreen.setEnabled(False)
        self.leave_fullscreen.triggered.connect(lambda: self.set_fullscreen(False))
        self.addAction(self.leave_fullscreen)
        self.mode_actions: list[QAction] = []
        for index, mode in enumerate(MODES):
            action = self._add_action(
                f"mode_{mode}", mode_title(mode),
                lambda _c=False, name=mode: self.show_mode(name),
                QKeySequence(f"Ctrl+{index + 1}"),
            )
            self.mode_actions.append(action)
        self.action_map = self.actions

    def _build_menus(self) -> None:
        """Create File, Edit, View and Help, one menu bar for the one window."""
        bar = self.menuBar()
        self.file_menu = bar.addMenu(tr("File"))
        self.edit_menu = bar.addMenu(tr("Edit"))
        self.view_menu = bar.addMenu(tr("View"))
        self.help_menu = bar.addMenu(tr("Help"))

        for key in ("open_image", "export_image", "export_text", None,
                    "bake_source", "restore_original", None,
                    "load_preset", "save_preset", None,
                    "get_from_photocraft", "send_to_photocraft"):
            self._menu_item(self.file_menu, key)
        for key in ("undo", "redo", None, "randomize", "mutate", "reroll"):
            self._menu_item(self.edit_menu, key)
        for key in ("mode_before", "mode_after", "mode_split", "toggle_split", None,
                    "zoom_fit", "zoom_100", "zoom_200", "zoom_400", None,
                    "snapshots", "toggle_looks", "fullscreen", None):
            self._menu_item(self.view_menu, key)
        self.view_menu.addActions(self.mode_actions)
        self._build_help_menu()

    def _menu_item(self, menu: QMenu, key: str | None) -> None:
        """Append a separator (None) or one registered action to menu."""
        if key is None:
            menu.addSeparator()
        else:
            menu.addAction(self.actions[key])

    def _build_help_menu(self) -> None:
        """Add Help: the interface language and About."""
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
            lambda: QMessageBox.about(self, APP_NAME, f"{APP_NAME} {__version__}")
        )

    def _choose_language(self, code: str) -> None:
        """Remember the language; the interface is built once, so it applies on restart."""
        save_language(code)
        for action in self.help_menu.findChildren(QAction):
            if action.objectName().startswith("language_"):
                action.setChecked(action.objectName() == f"language_{code}")
        self.status(tr("Restart Lattice to apply the language."))

    # --- left drawer and responsive layout -----------------------------------------

    def _on_looks_action(self, checked: bool) -> None:
        """Mirror the View menu action into the drawer state."""
        self._set_looks_open(bool(checked))

    def _open_looks_drawer(self) -> None:
        """Open the drawer from its rail or from the inspector Save button."""
        self._set_looks_open(True)

    def _close_looks_drawer(self) -> None:
        """Fold the drawer from its own collapse button."""
        self._set_looks_open(False)

    def toggle_looks_drawer(self) -> None:
        """Flip the drawer and let the narrow exclusion follow."""
        self._set_looks_open(not self._drawer_visible())

    def _drawer_visible(self) -> bool:
        """Return True when the drawer is the side panel the layout should show."""
        if self.width() >= NARROW_STUDIO_WIDTH:
            return self._looks_open
        return self._narrow_drawer_open

    def _set_looks_open(self, opened: bool) -> None:
        """Record the wish of the user and reapply the layout at once."""
        if self.width() >= NARROW_STUDIO_WIDTH:
            self._looks_open = opened
        else:
            self._narrow_drawer_open = opened
            if opened:
                # Keep the wide preference in step: widening then keeps the drawer open.
                self._looks_open = True
        self._apply_looks_layout()

    def _apply_looks_layout(self) -> None:
        """Show the drawer and the inspector under the narrow exclusion rule."""
        wide = self.width() >= NARROW_STUDIO_WIDTH
        drawer_visible = self._looks_open if wide else self._narrow_drawer_open
        self.looks_drawer.setVisible(drawer_visible)
        self.looks_rail.setVisible(not drawer_visible)
        # Below the threshold the two side panels exclude each other; above it they sit
        # side by side, which is the point of the threshold.
        self.dock.setVisible(wide or not drawer_visible)
        action = self.actions.get("toggle_looks")
        if action is not None:
            action.blockSignals(True)
            action.setChecked(drawer_visible)
            action.blockSignals(False)

    def _on_resized(self) -> None:
        """Fold the drawer when a wide window becomes narrow, and reapply the layout."""
        wide = self.width() >= NARROW_STUDIO_WIDTH
        if self._was_wide is None:
            self._was_wide = wide
        elif wide != self._was_wide:
            self._was_wide = wide
            # Entering or leaving the narrow range always returns to the default: the
            # inspector shows, the drawer folds, until the user asks for it again.
            self._narrow_drawer_open = False
        self._apply_looks_layout()

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt signature)
        """Reapply the responsive rule after every geometry change."""
        super().resizeEvent(event)
        if hasattr(self, "looks_drawer") and hasattr(self, "dock"):
            self._on_resized()

    def _is_text_field(self, widget: QWidget | None) -> bool:
        """Return True when the focused widget must receive the letter L as text."""
        current = widget
        while current is not None:
            if isinstance(
                current, (QLineEdit, QAbstractSpinBox, QTextEdit, QPlainTextEdit)
            ):
                return True
            if isinstance(current, QComboBox) and current.isEditable():
                return True
            current = current.parentWidget()
        return False

    def keyPressEvent(self, event) -> None:  # noqa: N802 (Qt signature)
        """Toggle the drawer on L, never while the user is typing in a field."""
        no_modifiers = event.modifiers() == Qt.KeyboardModifier.NoModifier
        if (
            event.key() == Qt.Key.Key_L
            and no_modifiers
            and not self._is_text_field(QApplication.focusWidget())
        ):
            self.toggle_looks_drawer()
            event.accept()
            return
        super().keyPressEvent(event)

    # --- inspector -----------------------------------------------------------------

    def _build_dock(self) -> None:
        """Build the scrolling inspector: mode bar, header, short controls, Advanced."""
        self.inspector = Inspector(self)
        self.mode_bar = StudioModeBar(self.inspector.page)
        self.mode_bar.mode_changed.connect(self.show_mode)
        self.inspector.add_widget(self.mode_bar)
        self.inspector.add_header(
            self.actions["open_image"], self.actions["export_image"],
            self._settings, self.actions["bake_source"],
        )
        self._build_active_look_bar()
        self._build_dither_section()
        self._build_glyph_section()
        self._build_glitch_section()
        self._build_effects_section()
        self._build_advanced_section()
        self.dock = dock_inspector(self, self.inspector)

    def _build_active_look_bar(self) -> None:
        """Build the compact active-look row that replaces the 48-entry preset menu."""
        page = self.inspector.page
        bar = QWidget(page)
        bar.setObjectName("active_look_bar")
        bar.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        row = QHBoxLayout(bar)
        row.setContentsMargins(10, 6, 6, 6)
        row.setSpacing(6)
        self.active_look_label = QLabel(tr("Custom look"), bar)
        self.active_look_label.setObjectName("active_look_name")
        self.active_look_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        self.active_look_label.setMinimumWidth(0)
        row.addWidget(self.active_look_label, 1)
        self.active_look_modified_badge = QLabel(tr("modified"), bar)
        self.active_look_modified_badge.setObjectName("active_look_modified")
        self.active_look_modified_badge.setVisible(False)
        row.addWidget(self.active_look_modified_badge)
        self.save_look_button = QPushButton(tr("Save"), bar)
        self.save_look_button.setObjectName("save_look_button")
        self.save_look_button.clicked.connect(self._open_look_save)
        row.addWidget(self.save_look_button)
        self.inspector.add_widget(bar)
        self.active_look_bar = bar
        self._update_active_look_bar()

    def _build_dither_section(self) -> None:
        """Build the Dither base controls: style, algorithm, palette and tone."""
        page = self.inspector.page
        self.section_dither = self.inspector.add_section("dither", tr("Dither"))
        self._dither_styles: dict[str, list[tuple[str, str]]] = {
            name: [] for name, _ in DITHER_STYLES
        }
        self._dither_style_of: dict[str, str] = {}
        named = {aid: name for name, ids in DITHER_STYLES for aid in ids}
        for info in list_algorithms():
            style = named.get(info.id) or FAMILY_STYLES.get(info.family, "Organic")
            self._dither_styles[style].append((tr(info.name), info.id))
            self._dither_style_of[info.id] = style
        self.dither_style_combo = StepCombo(page)
        self.dither_style_combo.setObjectName("dither_style_combo")
        self.dither_style_combo.set_items((tr(name), name) for name, _ in DITHER_STYLES)
        self.dither_algo_combo = StepCombo(page)
        self.dither_algo_combo.setObjectName("dither_algorithm_combo")
        self.section_dither.add(self.dither_style_combo)
        self.section_dither.add(labelled(tr("Algorithm"), self.dither_algo_combo, page))
        # The key settings of the active algorithm, right under its name: a serpentine
        # switch or a strength slider must not hide behind the folded Advanced section.
        self.simple_algo_params = ParamForm((), page)
        self.simple_algo_params.setObjectName("simple_algo_params")
        self.simple_algo_params.changed.connect(self._on_simple_algo_params)
        self.section_dither.add(self.simple_algo_params)
        self.dither_palette_combo = StepCombo(page)
        self.dither_palette_combo.setObjectName("dither_palette_combo")
        from lattice.palettes.builtin import builtin_names

        self.dither_palette_combo.set_items((name, name) for name in builtin_names())
        self.dither_swatches = SwatchStrip(page)
        self.dither_swatches.set_editable(True)
        self._connect_swatches(self.dither_swatches)
        self.section_dither.add(labelled(tr("Palette"), self.dither_palette_combo, page))
        self.section_dither.add(self.dither_swatches)
        self.section_dither.add(self._build_extract_row(page))
        self.dither_renderer_combo = QComboBox(page)
        self.dither_renderer_combo.setObjectName("dither_renderer_combo")
        for label, renderer in DITHER_RENDERERS:
            self.dither_renderer_combo.addItem(tr(label), renderer)
        self.section_dither.add(labelled(tr("Renderer"), self.dither_renderer_combo, page))
        self.dither_adjust = self._adjust_section("dither_adjust", page)
        self.dither_sliders = {
            "pixel_size": IntSlider(tr("Scale"), 1, 32, 1, page),
            "brightness": IntSlider(tr("Brightness"), -100, 100, 0, page),
            "contrast": IntSlider(tr("Contrast"), -100, 100, 0, page),
            "gamma": IntSlider(tr("Midtones"), -100, 100, 0, page),
            "saturation": IntSlider(tr("Saturation"), -100, 100, 0, page),
        }
        self._add_sliders(self.dither_adjust, self.dither_sliders, self._on_dither_slider)
        self.dither_style_combo.activated.connect(self._on_dither_style_chosen)
        self.dither_algo_combo.activated.connect(self._on_dither_algorithm_chosen)
        self.dither_palette_combo.activated.connect(self._on_dither_palette_chosen)
        self.dither_renderer_combo.currentIndexChanged.connect(
            self._on_dither_renderer_chosen
        )

    def _build_extract_row(self, page: QWidget) -> QWidget:
        """Build the compact 1-click Extract row: a button and its colour count."""
        row = QWidget(page)
        row.setObjectName("simple_extract_row")
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.simple_extract_button = QPushButton(tr("Extract"), row)
        self.simple_extract_button.setObjectName("simple_extract_button")
        self.simple_extract_button.setToolTip(
            tr("Extract the colours of the loaded image into the palette")
        )
        self.simple_extract_k = QSpinBox(row)
        self.simple_extract_k.setObjectName("simple_extract_k")
        self.simple_extract_k.setRange(2, 16)
        self.simple_extract_k.setValue(8)
        self.simple_extract_k.setToolTip(tr("Number of colours to extract"))
        self.simple_extract_button.clicked.connect(self._extract_palette_now)
        layout.addWidget(self.simple_extract_button)
        layout.addWidget(self.simple_extract_k)
        layout.addStretch(1)
        return row

    def _connect_swatches(self, strip: SwatchStrip) -> None:
        """Let a swatch strip drive the one palette: edit, add and remove, all live."""
        strip.color_edited.connect(self._on_swatch_edited)
        strip.color_added.connect(self._on_swatch_added)
        strip.color_removed.connect(self._on_swatch_removed)

    def _build_glyph_section(self) -> None:
        """Build the Glyph base controls: Script Slayer renderer, ramp, font and colour."""
        page = self.inspector.page
        self.section_glyph = self.inspector.add_section("glyph", tr("Glyph"))
        self.glyph_style_combo = StepCombo(page)
        self.glyph_style_combo.setObjectName("glyph_style_combo")
        self.glyph_style_combo.set_items((tr(name), name) for name, _ in GLYPH_STYLES)
        self.glyph_renderer_combo = StepCombo(page)
        self.glyph_renderer_combo.setObjectName("glyph_renderer_combo")
        self.section_glyph.add(self.glyph_style_combo)
        self.section_glyph.add(labelled(tr("Renderer"), self.glyph_renderer_combo, page))

        self._glyph_catalogue = load_catalogue()
        self.glyph_category_combo = StepCombo(page)
        self.glyph_category_combo.setObjectName("glyph_category_combo")
        self.glyph_category_combo.set_items(
            (category.name, category.id) for category in self._glyph_catalogue.categories
        )
        self.glyph_category_row = labelled(tr("Category"), self.glyph_category_combo, page)
        self.section_glyph.add(self.glyph_category_row)
        self.glyph_set_combo = StepCombo(page)
        self.glyph_set_combo.setObjectName("glyph_set_combo")
        self.glyph_set_row = labelled(tr("Character set"), self.glyph_set_combo, page)
        self.section_glyph.add(self.glyph_set_row)
        self.glyph_simple_preview = QLabel(page)
        self.glyph_simple_preview.setObjectName("glyph_simple_preview")
        self.glyph_simple_preview.setMinimumHeight(PREVIEW_CELL[1] + 4)
        self.glyph_simple_preview.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        self.section_glyph.add(self.glyph_simple_preview)
        self.glyph_inject_edit = QLineEdit(page)
        self.glyph_inject_edit.setObjectName("glyph_inject_edit")
        self.glyph_inject_edit.setPlaceholderText(tr("Custom characters (e.g. LATTICE)..."))
        self.glyph_inject_edit.setClearButtonEnabled(True)
        self.glyph_inject_edit.textEdited.connect(self._on_glyph_inject)
        self.section_glyph.add(self.glyph_inject_edit)

        self.glyph_font_combo = QComboBox(page)
        self.glyph_font_combo.setObjectName("glyph_font_combo")
        self.glyph_font_combo.setMinimumContentsLength(10)
        self.glyph_font_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.glyph_font_combo.addItem(tr("Bundled default"), None)
        for name, path in list_system_fonts():
            self.glyph_font_combo.addItem(name, path)
        self.glyph_font_combo.currentIndexChanged.connect(self._on_glyph_font_chosen)
        self.glyph_font_row = labelled(tr("Font"), self.glyph_font_combo, page)
        self.section_glyph.add(self.glyph_font_row)

        self.glyph_use_palette_row = self._switch_row(
            page, tr("Use palette"), "glyph_use_palette_switch"
        )
        self.glyph_use_palette_switch = self.glyph_use_palette_row.switch
        self.glyph_use_palette_switch.toggled.connect(self._on_glyph_use_palette)
        self.section_glyph.add(self.glyph_use_palette_row)
        self.glyph_palette_combo = StepCombo(page)
        self.glyph_palette_combo.setObjectName("glyph_palette_combo")
        from lattice.palettes.builtin import builtin_names

        self.glyph_palette_combo.set_items((name, name) for name in builtin_names())
        self.glyph_swatches = SwatchStrip(page)
        self.glyph_swatches.set_editable(True)
        self._connect_swatches(self.glyph_swatches)
        self.glyph_colour_row = labelled(tr("Colour"), self.glyph_palette_combo, page)
        self.section_glyph.add(self.glyph_colour_row)
        self.section_glyph.add(self.glyph_swatches)

        chips = QWidget(page)
        chips.setObjectName("glyph_colour_chips")
        chip_layout = QHBoxLayout(chips)
        chip_layout.setContentsMargins(0, 0, 0, 0)
        chip_layout.setSpacing(6)
        self.glyph_bg_chip = QPushButton(tr("Background"), chips)
        self.glyph_bg_chip.setObjectName("glyph_bg_chip")
        self.glyph_bg_chip.clicked.connect(lambda: self._edit_glyph_colour("bg"))
        self.glyph_fg_chip = QPushButton(tr("Ink"), chips)
        self.glyph_fg_chip.setObjectName("glyph_fg_chip")
        self.glyph_fg_chip.clicked.connect(lambda: self._edit_glyph_colour("fg"))
        chip_layout.addWidget(self.glyph_bg_chip, 1)
        chip_layout.addWidget(self.glyph_fg_chip, 1)
        self.glyph_colour_chips = chips
        self.section_glyph.add(chips)

        self.glyph_brightness_row = self._switch_row(
            page, tr("Brightness matched"), "glyph_brightness_matched_switch"
        )
        self.glyph_brightness_matched_switch = self.glyph_brightness_row.switch
        self.glyph_brightness_matched_switch.toggled.connect(
            lambda on: self._on_glyph_switch("brightness_matched", on)
        )
        self.section_glyph.add(self.glyph_brightness_row)
        self.glyph_edges_row = self._switch_row(
            page, tr("Contour edges"), "glyph_edges_switch"
        )
        self.glyph_edges_switch = self.glyph_edges_row.switch
        self.glyph_edges_switch.toggled.connect(
            lambda on: self._on_glyph_switch("edges", on)
        )
        self.section_glyph.add(self.glyph_edges_row)
        self.glyph_edge_threshold = IntSlider(tr("Edge threshold"), 5, 95, 25, page)
        self.glyph_edge_threshold.setObjectName("glyph_edge_threshold")
        self.glyph_edge_threshold.changed.connect(self._on_glyph_edge_threshold)
        self.section_glyph.add(self.glyph_edge_threshold)
        self.glyph_invert_row = self._switch_row(
            page, tr("Invert"), "glyph_invert_switch"
        )
        self.glyph_invert_switch = self.glyph_invert_row.switch
        self.glyph_invert_switch.toggled.connect(
            lambda on: self._on_glyph_switch("invert", on)
        )
        self.section_glyph.add(self.glyph_invert_row)

        self.glyph_adjust = self._adjust_section("glyph_adjust", page)
        self.glyph_sliders = {
            "pixel_size": IntSlider(tr("Cell size"), 1, 32, 8, page),
            "offset": IntSlider(tr("Character offset"), -100, 100, 0, page),
            "threshold": IntSlider(tr("Threshold"), 0, 100, 50, page),
            "brightness": IntSlider(tr("Brightness"), -100, 100, 0, page),
            "contrast": IntSlider(tr("Contrast"), -100, 100, 0, page),
            "gamma": IntSlider(tr("Midtones"), -100, 100, 0, page),
            "saturation": IntSlider(tr("Saturation"), -100, 100, 0, page),
        }
        self._add_sliders(self.glyph_adjust, self.glyph_sliders, self._on_glyph_slider)
        self.glyph_style_combo.activated.connect(self._on_glyph_style_chosen)
        self.glyph_renderer_combo.activated.connect(self._on_glyph_renderer_chosen)
        self.glyph_palette_combo.activated.connect(self._on_glyph_palette_chosen)
        self.glyph_category_combo.activated.connect(self._on_glyph_category_chosen)
        self.glyph_set_combo.activated.connect(self._on_glyph_set_chosen)

    def _switch_row(self, page: QWidget, text: str, name: str) -> QWidget:
        """Build a labelled Switch row, exposing its switch as ``row.switch``."""
        row = QWidget(page)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        label = QLabel(text, row)
        switch = Switch(row)
        switch.setObjectName(name)
        switch.set_on_color(QColor(MODE_COLORS["glyph"]))
        layout.addWidget(label, 1)
        layout.addWidget(switch, 0)
        row.switch = switch  # type: ignore[attr-defined]
        return row

    def _build_glitch_section(self) -> None:
        """Build the Glitch base controls: the shared tone sliders only."""
        page = self.inspector.page
        self.section_glitch = self.inspector.add_section("glitch", tr("Glitch"))
        self.glitch_adjust = self._adjust_section("glitch_adjust", page)
        self.glitch_sliders = {
            "brightness": IntSlider(tr("Brightness"), -100, 100, 0, page),
            "contrast": IntSlider(tr("Contrast"), -100, 100, 0, page),
            "saturation": IntSlider(tr("Saturation"), -100, 100, 0, page),
        }
        self._add_sliders(self.glitch_adjust, self.glitch_sliders, self._on_glitch_slider)

    def _adjust_section(self, key: str, page: QWidget):
        """Add one Adjust section with a Reset trailing button and return it."""
        section = self.inspector.add_section(key, tr("Adjust"))
        reset = section.add_trailing(QPushButton(tr("Reset"), page))
        reset.setObjectName(f"{key}_reset")
        reset.clicked.connect(lambda: self._reset_adjust(key))
        return section

    def _add_sliders(self, section, sliders: dict[str, IntSlider],
                     handler: Callable[[str, int], None]) -> None:
        """Append sliders to section, each reporting (field, value) to handler."""
        for key, slider in sliders.items():
            slider.setObjectName(f"simple_{key}")
            section.add(slider)
            slider.changed.connect(lambda value, field=key: handler(field, value))

    def _build_effects_section(self) -> None:
        """Build the shared post-effect cards, the Add effect picker and the Masks jump."""
        page = self.inspector.page
        self.section_effects = self.inspector.add_section("effects", tr("Effects"))
        self.effect_rows = EffectRows(page)
        self.effect_rows.set_mode_color(self._mode)
        self.effect_rows.params_changed.connect(self._on_row_params)
        self.effect_rows.enabled_changed.connect(self._on_row_enabled)
        self.effect_rows.remove_requested.connect(self._on_row_removed)
        self.effect_rows.move_requested.connect(self._on_row_moved)
        self.effect_rows.mask_changed.connect(self._on_row_mask_changed)
        self.section_effects.add(self.effect_rows)
        self.effect_picker = EffectPickerPopover(self)
        self.effect_picker.effect_chosen.connect(self._add_effect)
        self.add_effect_button = QToolButton(page)
        self.add_effect_button.setObjectName("add_effect_button")
        self.add_effect_button.setText(tr("+ Add effect"))
        self.add_effect_button.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self.add_effect_button.clicked.connect(
            lambda: self.effect_picker.open_for(self.add_effect_button)
        )
        self.masks_button = QPushButton(tr("Masks"), page)
        self.masks_button.setObjectName("edit_masks_button")
        self.masks_button.setToolTip(tr("Paint and assign the masks of the effects"))
        self.masks_button.clicked.connect(self._open_masks_tab)
        row = QWidget(page)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        layout.addWidget(self.add_effect_button, 1)
        layout.addWidget(self.masks_button)
        self.section_effects.add(row)

    def _build_advanced_section(self) -> None:
        """Build the folded Advanced section with the full expert panels."""
        page = self.inspector.page
        section = self.inspector.add_section(
            "advanced", tr("Advanced"), collapsible=True, collapsed=True
        )
        self.section_advanced = section
        subtitle = QLabel(tr("Fix source image"), section)
        subtitle.setObjectName("advanced_subtitle")
        section.add(subtitle)
        for key, hint in (
            ("prepare_source", "For pixel art that was upscaled or blurred"),
            ("descreen", "For scans of magazines, posters or comics"),
        ):
            section.add(self._source_fix_row(self.actions[key], tr(hint), page))
        self.advanced_tabs = QTabWidget(section)
        self.advanced_tabs.setObjectName("advanced_tabs")
        self.algorithm_panel = AlgorithmPanel(self.advanced_tabs)
        self.palette_panel = DitherPalettePanel(self.advanced_tabs)
        self.effects_expert = GlitchEffectsPanel(self.advanced_tabs)
        self.renderer_panel = RendererPanel(self.advanced_tabs)
        self.glyph_browser = GlyphBrowser(self.advanced_tabs)
        self.mask_panel = MaskPanel(self.advanced_tabs)
        self.seed_panel = SeedPanel(self.advanced_tabs)
        self.panels: dict[str, QWidget] = {
            "algorithm": self.algorithm_panel,
            "palette": self.palette_panel,
            "effects": self.effects_expert,
            "renderer": self.renderer_panel,
            "ramps": self.glyph_browser,
            "masks": self.mask_panel,
            "seed": self.seed_panel,
        }
        for key, panel in self.panels.items():
            self.advanced_tabs.addTab(panel, tr(key.capitalize()))
        section.add(self.advanced_tabs)
        self.algorithm_panel.changed.connect(
            lambda: self._on_expert_changed("algorithm")
        )
        self.palette_panel.changed.connect(lambda: self._on_expert_changed("palette"))
        self.renderer_panel.changed.connect(lambda: self._on_expert_changed("renderer"))
        self.effects_expert.changed.connect(lambda: self._on_expert_changed("effects"))
        self.glyph_browser.ramp_chosen.connect(self._on_ramp_chosen)
        self.seed_panel.seed_changed.connect(self.set_seed)
        self.seed_panel.reroll_requested.connect(self.reroll)
        self.seed_panel.lock_changed.connect(self.toggle_lock)
        self.mask_panel.masks_changed.connect(self._on_masks_changed)
        self.mask_panel.mask_painted.connect(lambda _mask_id: self._on_masks_changed())
        self.mask_panel.failed.connect(self.status)
        self.renderer_panel.set_renderer(self.spec.renderer, dict(self.spec.renderer_style))

    def _source_fix_row(self, action: QAction, hint: str, parent: QWidget) -> QWidget:
        """Return one source-fix row: the switch with its label, and a grey hint below."""
        row = QWidget(parent)
        column = QVBoxLayout(row)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(2)
        column.addWidget(switch_for(action, row, "dither"))
        caption = QLabel(hint, row)
        caption.setObjectName("advanced_hint")
        caption.setWordWrap(True)
        column.addWidget(caption)
        return row

    def _build_snapshots_dock(self) -> None:
        """Create the bottom snapshots dock, hidden by default."""
        self.snapshot_panel = SnapshotPanel(self, tr=tr)
        self.snapshots_dock = QDockWidget(tr("Snapshots"), self)
        self.snapshots_dock.setObjectName("snapshots_dock")
        self.snapshots_dock.setAllowedAreas(
            Qt.DockWidgetArea.BottomDockWidgetArea
            | Qt.DockWidgetArea.RightDockWidgetArea
            | Qt.DockWidgetArea.LeftDockWidgetArea
        )
        self.snapshots_dock.setWidget(self.snapshot_panel)
        self.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, self.snapshots_dock)
        self.snapshots_dock.hide()
        self.snapshots_dock.visibilityChanged.connect(
            lambda visible: self.actions["snapshots"].setChecked(visible)
        )
        self.snapshot_panel.snapshot_requested.connect(self.take_snapshot)
        self.snapshot_panel.snapshot_selected.connect(self.restore_snapshot)

    def _build_status_bar(self) -> None:
        """Build the shared bottom bar with timing, preset, bridge and history."""
        bar = BottomBar(self.canvas, self.actions, self)
        self.setStatusBar(bar)
        self.bottom_bar = bar
        self.render_time_label = QLabel(tr("Render: -"), self)
        self.render_time_label.setObjectName("render_time_label")
        self.grid_label = QLabel(self)
        self.grid_label.setObjectName("grid_label")
        self.indicator = PresetIndicator(self)
        self.indicator.set_image_loaded(False)
        # The bridge state is a dot plus one short word; the full sentence stays in the
        # tooltip. The old "PhotoCraft : déconnecté" stole 130 px from a 1024 px bar.
        self.connection_label = QLabel("PhotoCraft", self)
        self.connection_label.setObjectName("connection_label")
        self.connection_label.setToolTip(tr("PhotoCraft: unknown"))
        self.version_label = QLabel(self)
        self.version_label.setObjectName("version_warning")
        # Informative labels shrink before they widen the window: their text is a detail,
        # the canvas is the subject.
        for label, width in (
            (self.grid_label, 150),
            (self.indicator, 150),
            (self.connection_label, 110),
            (self.version_label, 180),
            (self.render_time_label, 110),
        ):
            label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            label.setMaximumWidth(width)
        bar.add_left(self.render_time_label)
        for widget in (self.grid_label, self.indicator, self.connection_label,
                       self.version_label):
            bar.add_right(widget)
        bar.showMessage(tr("Ready"))

    # --- worker --------------------------------------------------------------------

    def _start_worker(self) -> None:
        """Create the studio render worker in its own thread and connect its signals."""
        self.thread = QThread(self)
        self.worker = StudioWorker(bridge=True, shortcut_name="PhotoCraft (Lattice Studio)")
        self.worker.moveToThread(self.thread)
        self.thread.started.connect(self.worker.start)
        self.thread.finished.connect(self.worker.deleteLater)
        self.preview_requested.connect(self.worker.request_preview)
        self.send_requested.connect(self.worker.request_send)
        self.get_requested.connect(self.worker.request_get)
        self.source_changed.connect(self.worker.set_source)
        self.context_changed.connect(self.worker.set_context)
        self.bake_requested.connect(self.worker.request_bake)
        self.worker.preview_ready.connect(self._on_preview)
        self.worker.image_ready.connect(self.receive_image)
        self.worker.send_finished.connect(self._on_send_finished)
        self.worker.failed.connect(self.report)
        self.worker.bake_ready.connect(self._on_bake_ready)
        self.worker.bake_failed.connect(self._on_bake_failed)
        self.worker.progress.connect(self.status)
        self.worker.connection_state.connect(self.set_connection_state)
        self.worker.version_status_ready.connect(self._on_version_status)
        QApplication.instance().aboutToQuit.connect(self.shutdown)
        self.thread.start()

    def shutdown(self) -> None:
        """Stop the render worker, the thumbnail pool and the bridge probe; idempotent."""
        drawer = getattr(self, "looks_drawer", None)
        if drawer is not None:
            drawer.shutdown()
        if self.thread is not None:
            thread = self.thread
            if self.worker is not None:
                self.worker.stop_probing()
            thread.quit()
            if not thread.wait(WORKER_STOP_MS):
                LOGGER.warning("the studio worker did not stop within %d ms", WORKER_STOP_MS)
                thread.wait()
            self.thread = self.worker = None
        app = QApplication.instance()
        if app is not None:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)
                try:
                    app.aboutToQuit.disconnect(self.shutdown)
                except (RuntimeError, TypeError):
                    LOGGER.debug("aboutToQuit was already disconnected")

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 (Qt signature)
        """Remember the window size and stop every worker before closing."""
        self._remember_window()
        self.looks_drawer.shutdown()
        self.shutdown()
        super().closeEvent(event)

    # --- mode switching ------------------------------------------------------------

    def current_mode(self) -> str:
        """Return the active base mode."""
        return self._mode

    def show_mode(self, mode: str) -> None:
        """Switch the base mode while keeping source, effects, masks, history and snapshots."""
        if mode not in MODES:
            raise ValueError(f"unknown mode: {mode!r}")
        if mode != self._mode:
            self._remember_look(self._mode)
            self._mode = mode
            self._apply_look(mode)
            self._mark_look_modified()
        self._apply_mode_ui(mode)
        self._sync_all()
        self._settings.setValue(MODE_KEY, mode)
        self._record_state()
        self._request_preview()
        self.status(tr("Mode: {mode}", mode=mode_title(mode)))

    def _remember_look(self, mode: str) -> None:
        """Store the mode-specific base settings before leaving a mode."""
        if mode == "dither":
            self._dither_look = {
                "algorithm_id": self.spec.algorithm_id,
                "algorithm_params": copy.deepcopy(self.spec.algorithm_params),
                "palette": copy.deepcopy(self.spec.palette),
                "pixel_size": self.spec.pixel_size,
                "renderer": (
                    self.spec.renderer
                    if self.spec.renderer in {"pixel", "placed", "plotter", "stroke"}
                    else "pixel"
                ),
                # The style of a stroke/placed/plotter renderer survives the round-trip,
                # so switching away and back never resets it to an empty dict.
                "renderer_style": copy.deepcopy(self.spec.renderer_style),
            }
        elif mode == "glyph":
            self._glyph_look = {
                "renderer": self.spec.renderer,
                "renderer_style": copy.deepcopy(self.spec.renderer_style),
                "palette": copy.deepcopy(self.spec.palette),
                "pixel_size": self.spec.pixel_size,
                "algorithm_id": self.spec.algorithm_id,
                "algorithm_params": copy.deepcopy(self.spec.algorithm_params),
            }

    def _apply_look(self, mode: str) -> None:
        """Write the remembered base look of mode into the shared spec."""
        if mode == "dither":
            look = self._dither_look
            self.spec.algorithm_id = look.get("algorithm_id") or DITHER_DEFAULT_ALGORITHM
            self.spec.algorithm_params = copy.deepcopy(look.get("algorithm_params", {}))
            self.spec.palette = copy.deepcopy(
                look.get("palette") or PaletteSpec(source="builtin", name=DITHER_DEFAULT_PALETTE)
            )
            self.spec.pixel_size = int(look.get("pixel_size", 1))
            self.spec.renderer = str(look.get("renderer", "pixel"))
            style = look.get("renderer_style")
            self.spec.renderer_style = copy.deepcopy(style) if isinstance(style, dict) else {}
        elif mode == "glyph":
            look = self._glyph_look
            renderer = str(look.get("renderer") or GLYPH_DEFAULT_RENDERER)
            if renderer not in GLYPH_RENDERERS:
                renderer = GLYPH_DEFAULT_RENDERER
            style = look.get("renderer_style")
            if style is None:
                style = (
                    _default_glyph_look()
                    if renderer == GLYPH_DEFAULT_RENDERER
                    else dict(defaults_for(renderer))
                )
                style.setdefault("ramp", GLYPH_DEFAULT_RAMP)
            self.spec.renderer = renderer
            self.spec.renderer_style = copy.deepcopy(style)
            self.spec.palette = _glyph_palette(look.get("palette"))
            self.spec.algorithm_id = look.get("algorithm_id") or DITHER_DEFAULT_ALGORITHM
            self.spec.algorithm_params = copy.deepcopy(look.get("algorithm_params", {}))
            self.spec.pixel_size = int(look.get("pixel_size", 8))
        else:
            self.spec.algorithm_id = None
            self.spec.algorithm_params = {}
            self.spec.palette = None
            self.spec.renderer = "pixel"
            self.spec.renderer_style = {}
        self.spec.seed = self.controller.seed
        self.spec.post_effects = self.effect_stack.instances()

    def _apply_mode_ui(self, mode: str) -> None:
        """Paint the mode accent everywhere and show only its base sections."""
        self.setProperty("mode", mode)
        self._repolish()
        self.mode_bar.set_mode(mode)
        self.effect_rows.set_mode_color(mode)
        # Each base section owns a separate Adjust section (they are siblings, not children),
        # so hiding the base section alone left two "Adjust" blocks visible at once.
        for key in ("dither", "glyph", "glitch"):
            base = getattr(self, f"section_{key}")
            adjust = getattr(self, f"{key}_adjust")
            base.setVisible(mode == key)
            adjust.setVisible(mode == key)
        # The active-look row and the Effects section are the two stable blocks of the
        # studio: they stay visible in all three base modes.
        self.active_look_bar.setVisible(True)
        self.section_effects.setVisible(True)
        self._sync_expert_tabs(mode)
        self.setWindowTitle(f"{APP_NAME} {__version__} · {mode_title(mode)}")

    def _sync_expert_tabs(self, mode: str) -> None:
        """Disable the Algorithm and Palette expert tabs when Glitch ignores them.

        Glitch has no quantiser, so those panels cannot apply. Disabling the tabs says so
        instead of letting a click be silently dropped by ``_on_expert_changed``.
        """
        for key in ("algorithm", "palette"):
            panel = self.panels.get(key)
            if panel is None:
                continue
            index = self.advanced_tabs.indexOf(panel)
            if index < 0:
                continue
            enabled = mode != "glitch"
            self.advanced_tabs.setTabEnabled(index, enabled)
            hint = "" if enabled else tr("Not used in Glitch: switch to Dither or Glyph")
            self.advanced_tabs.setTabToolTip(index, hint)

    def _repolish(self) -> None:
        """Re-evaluate the QSS on this window and its children after a mode change."""
        style = self.style()
        if style is None:
            return
        for widget in (self, *self.findChildren(QWidget)):
            style.unpolish(widget)
            style.polish(widget)
        self.update()

    # --- spec, stack and preview ---------------------------------------------------

    def render_context(self) -> StudioRenderContext:
        """Return the immutable mask/stream snapshot the worker renders with.

        Streams are only sent when a module is locked: without a mask and without a lock
        the studio must render exactly what ``lattice.pipeline.render`` renders, so the
        worker is left free to delegate the whole spec to it (same effect seeds, same
        bytes) instead of re-deriving per-module streams.
        """
        count = len(self.effect_stack)
        locked = self.controller.locked()
        streams = (
            tuple(self.controller.module_seed_for(index) for index in range(count))
            if locked
            else ()
        )
        return StudioRenderContext(
            mask_ids=self.effect_stack.mask_ids(),
            masks={key: plane.copy() for key, plane in self.mask_panel.planes().items()},
            streams=streams,
            seed=self.spec.seed,
        )

    def _sync_spec_stack(self) -> None:
        """Mirror the shared stack and seed into the spec."""
        self.spec.post_effects = self.effect_stack.instances()
        self.spec.seed = self.controller.seed

    def _sync_all(self) -> None:
        """Show the one document in every compact control and every expert panel."""
        self._sync_spec_stack()
        self._sync_compact()
        if self.spec.palette is not None:
            self.algorithm_panel.load_from(self.spec)
            self.palette_panel.load_from(self.spec)
        try:
            self.renderer_panel.set_renderer(self.spec.renderer, dict(self.spec.renderer_style))
        except ValueError:
            LOGGER.warning("unknown renderer %r", self.spec.renderer)
        self.effects_expert.load(self.effect_stack, self.mask_panel.mask_ids())
        self.effect_rows.load(self.effect_stack, self.mask_panel.mask_ids())
        self.seed_panel.set_seed(self.controller.seed)
        self.seed_panel.set_modules(self.effect_stack.effect_ids(), self.controller.locked())

    def _sync_compact(self) -> None:
        """Show the spec in the short controls without announcing anything."""
        spec = self.spec
        style = self._dither_style_of.get(str(spec.algorithm_id))
        self.dither_style_combo.select_data(style)
        self.dither_algo_combo.set_items(self._dither_styles.get(str(style), []))
        self.dither_algo_combo.select_data(spec.algorithm_id)
        self._sync_simple_algo_params()
        builtin = spec.palette is not None and spec.palette.source == "builtin"
        self.dither_palette_combo.select_data(spec.palette.name if builtin else None)
        self.dither_swatches.set_colors(_spec_palette_colors(spec.palette))
        renderers = {renderer for _label, renderer in DITHER_RENDERERS}
        self.dither_renderer_combo.blockSignals(True)
        try:
            index = self.dither_renderer_combo.findData(
                spec.renderer if spec.renderer in renderers else "pixel"
            )
            self.dither_renderer_combo.setCurrentIndex(max(0, index))
        finally:
            self.dither_renderer_combo.blockSignals(False)
        self.dither_sliders["pixel_size"].set_value(spec.pixel_size)
        self.dither_sliders["brightness"].set_value(TONE[0](spec.brightness))
        self.dither_sliders["contrast"].set_value(TONE[0](spec.contrast))
        self.dither_sliders["gamma"].set_value(_MIDTONES[0](spec.gamma))
        self.dither_sliders["saturation"].set_value(TONE[0](spec.saturation))

        renderer = spec.renderer
        glyph_style = next(
            (name for name, ids in GLYPH_STYLES if renderer in ids), None
        )
        self.glyph_style_combo.select_data(glyph_style)
        self._fill_glyph_renderers(glyph_style)
        self.glyph_renderer_combo.select_data(renderer)
        self.glyph_palette_combo.select_data(spec.palette.name if builtin else None)
        self.glyph_swatches.set_colors(_spec_palette_colors(spec.palette))
        self.glyph_sliders["pixel_size"].set_value(spec.pixel_size)
        self.glyph_sliders["brightness"].set_value(TONE[0](spec.brightness))
        self.glyph_sliders["contrast"].set_value(TONE[0](spec.contrast))
        self.glyph_sliders["gamma"].set_value(_MIDTONES[0](spec.gamma))
        self.glyph_sliders["saturation"].set_value(TONE[0](spec.saturation))
        threshold = self._threshold_spec()
        self.glyph_sliders["threshold"].setVisible(threshold is not None)
        if threshold is not None:
            value = float(spec.renderer_style.get("threshold", threshold.default))
            self.glyph_sliders["threshold"].set_value(PERCENT[0](value))
        self._sync_glyph_controls()

        for key, slider in self.glitch_sliders.items():
            slider.set_value(TONE[0](getattr(spec, key)))

    def _sync_simple_algo_params(self) -> None:
        """Mirror the selected algorithm's key parameters in the compact form."""
        algorithm_id = self.spec.algorithm_id
        specs: tuple = ()
        if algorithm_id:
            try:
                specs = get_algorithm(str(algorithm_id)).params
            except KeyError:
                specs = ()
        if self.simple_algo_params.specs() != specs:
            self.simple_algo_params.set_specs(specs)
        self.simple_algo_params.set_values(dict(self.spec.algorithm_params))
        self.simple_algo_params.setVisible(bool(specs))

    def _sync_glyph_controls(self) -> None:
        """Show the current glyph style in every Script Slayer control, silently."""
        style = self.spec.renderer_style or {}
        renderer = self.spec.renderer
        ramp = str(style.get("ramp") or GLYPH_DEFAULT_RAMP)
        self._select_glyph_ramp(ramp)
        inject_text = str(style.get("inject") or "")
        self.glyph_inject_edit.blockSignals(True)
        try:
            # Only rewrite when the text really differs: setText moves the cursor to
            # the end, which would jump while typing in the middle of the field.
            if self.glyph_inject_edit.text() != inject_text:
                self.glyph_inject_edit.setText(inject_text)
        finally:
            self.glyph_inject_edit.blockSignals(False)
        self._sync_glyph_font(style.get("font"))
        use_palette = str(style.get("mode") or "mono") != "mono"
        self._set_switch(self.glyph_use_palette_switch, use_palette)
        self._set_switch(
            self.glyph_brightness_matched_switch, bool(style.get("brightness_matched"))
        )
        edges = bool(style.get("edges"))
        self._set_switch(self.glyph_edges_switch, edges)
        self._set_switch(self.glyph_invert_switch, bool(style.get("invert")))
        self.glyph_edge_threshold.set_value(
            PERCENT[0](float(style.get("edge_threshold", 0.25)))
        )
        self.glyph_sliders["offset"].set_value(TONE[0](float(style.get("offset", 0.0))))
        self._paint_glyph_chip(self.glyph_bg_chip, str(style.get("bg") or "#ffffff"))
        self._paint_glyph_chip(self.glyph_fg_chip, str(style.get("fg") or "#000000"))
        self._refresh_glyph_preview(ramp, style.get("font"), style)
        is_ramp = renderer == GLYPH_CATALOGUE_RENDERER
        colour = renderer in GLYPH_COLOUR_RENDERERS
        self.glyph_category_row.setVisible(is_ramp)
        self.glyph_set_row.setVisible(is_ramp)
        self.glyph_simple_preview.setVisible(is_ramp)
        self.glyph_inject_edit.setVisible(is_ramp)
        self.glyph_font_row.setVisible(renderer in GLYPH_FONT_RENDERERS)
        self.glyph_use_palette_row.setVisible(colour)
        self.glyph_colour_row.setVisible(self.spec.palette is not None)
        self.glyph_swatches.setVisible(self.spec.palette is not None)
        self.glyph_colour_chips.setVisible(self.spec.palette is not None)
        self.glyph_fg_chip.setVisible(colour and not use_palette)
        self.glyph_brightness_row.setVisible(is_ramp)
        self.glyph_edges_row.setVisible(is_ramp)
        self.glyph_edge_threshold.setVisible(is_ramp and edges)
        self.glyph_invert_row.setVisible(colour)
        self.glyph_sliders["offset"].setVisible(is_ramp)
        self.glyph_sliders["threshold"].setVisible(renderer in GLYPH_COLOUR_RENDERERS
                                                   and self._threshold_spec() is not None)

    def _set_switch(self, switch: Switch, checked: bool) -> None:
        """Set a switch state without announcing it."""
        switch.blockSignals(True)
        try:
            switch.setChecked(bool(checked))
        finally:
            switch.blockSignals(False)

    def _select_glyph_ramp(self, ramp: str) -> None:
        """Move the Category and Character set combos onto ramp, silently."""
        found = next(
            (entry for entry in self._glyph_catalogue.ramps() if entry.ramp == ramp), None
        )
        if found is None:
            return
        category = self._glyph_catalogue.category(found.category_id)
        self.glyph_category_combo.select_data(category.id)
        self.glyph_set_combo.set_items(
            (entry.name, entry.id) for entry in category.ramps
        )
        self.glyph_set_combo.select_data(found.id)

    def _sync_glyph_font(self, font: object) -> None:
        """Select the installed font the style names, or the bundled default."""
        index = self.glyph_font_combo.findData(font)
        self.glyph_font_combo.blockSignals(True)
        try:
            self.glyph_font_combo.setCurrentIndex(max(0, index))
        finally:
            self.glyph_font_combo.blockSignals(False)

    def _paint_glyph_chip(self, chip: QPushButton, color: str) -> None:
        """Paint a colour chip with color and a readable label.

        A transparent background is shown as such: the label reads Transparent and the
        chip wears a dashed border instead of a flat colour, so the state is visible
        at a glance.
        """
        normalized = normalize_hex(color)
        if normalized is None:
            # A #RRGGBBAA colour from the wheel or a preset keeps its six RGB digits: the
            # chip only shows the colour, the alpha stays in the renderer style.
            raw = str(color).strip().lstrip("#")
            if len(raw) == 8 and all(char in "0123456789abcdefABCDEF" for char in raw):
                normalized = "#" + raw[:6].upper()
        normalized = normalized or "#000000"
        label = chip.property("chip_label") or chip.text()
        chip.setProperty("chip_label", label)
        if normalized == "transparent":
            chip.setText(tr("Transparent"))
            chip.setStyleSheet(
                f"QPushButton#{chip.objectName()} {{"
                " background-color: #141416; color: #A3A3A8;"
                " border: 1px dashed #6B6B6B; border-radius: 6px; padding: 5px 8px;"
                " text-align: center; }"
                f"QPushButton#{chip.objectName()}:hover {{ border-color: #9BE15D; }}"
            )
            chip.setProperty("chip_color", "transparent")
            chip.setToolTip(f"{label}: {tr('Transparent')}")
            chip.setAccessibleName(f"{label}: {tr('Transparent')}")
            return
        chip.setText(label)
        color_value = QColor(normalized)
        ink = "#0B0B0C" if color_value.lightnessF() > 0.55 else "#EDEDED"
        chip.setStyleSheet(
            f"QPushButton#{chip.objectName()} {{"
            f" background-color: {normalized}; color: {ink};"
            " border: 1px solid #2A2A2E; border-radius: 6px; padding: 5px 8px;"
            " text-align: center; }"
            f"QPushButton#{chip.objectName()}:hover {{ border-color: #9BE15D; }}"
        )
        chip.setProperty("chip_color", normalized)
        chip.setToolTip(f"{label}: {normalized}")
        chip.setAccessibleName(f"{label}: {normalized}")

    def _refresh_glyph_preview(self, ramp: str, font: object, style: dict) -> None:
        """Draw the live ramp preview, once per ramp, font and colour pair."""
        if self.spec.renderer != GLYPH_CATALOGUE_RENDERER:
            return
        key = (
            ramp,
            str(font or ""),
            str(style.get("fg") or GLYPH_FG),
            str(style.get("bg") or GLYPH_BG),
        )
        if key == self._glyph_preview_key:
            return
        try:
            rgb8 = render_ramp_preview(
                ramp,
                font=None if font is None else str(font),
                cell=PREVIEW_CELL,
                fg=str(style.get("fg") or GLYPH_FG),
                bg=str(style.get("bg") or GLYPH_BG),
            )
        except Exception:  # noqa: BLE001 - a broken font must not break the inspector
            self.glyph_simple_preview.clear()
            self._glyph_preview_key = None
            return
        self.glyph_simple_preview.setPixmap(_rgb8_pixmap(rgb8))
        self._glyph_preview_key = key

    def _threshold_spec(self):
        """Return the threshold option of the current glyph renderer, or None."""
        for spec in specs_for(self.spec.renderer):
            if spec.key == "threshold":
                return spec
        return None

    def _fill_glyph_renderers(self, style: object) -> None:
        """Offer the renderers of one glyph style in the renderer combo."""
        names = dict(GLYPH_STYLES).get(str(style), ())
        known = set(list_renderers())
        self.glyph_renderer_combo.set_items(
            (tr(RENDERER_NAMES.get(name, name)), name) for name in names if name in known
        )

    def _request_preview(self) -> None:
        """Ask the worker for a debounced preview of the one document."""
        if self.prepared_source is None:
            return
        self._sync_spec_stack()
        self.context_changed.emit(self.render_context())
        self.preview_requested.emit(copy.deepcopy(self.spec))

    def _on_preview(self, result: PreviewResult) -> None:
        """Show a finished preview, dropping results older than the last one shown."""
        if result.job < self._applied_job:
            return
        self._applied_job = result.job
        self._last_image = result.image
        self.canvas.set_original(result.original)
        self.canvas.set_image(result.image)
        self.stack.setCurrentWidget(self.canvas)
        self.set_render_time(result.seconds)

    def set_render_time(self, seconds: float | None) -> None:
        """Show the last render time in the bottom bar."""
        if seconds is None:
            self.render_time_label.setText(tr("Render: -"))
        else:
            self.render_time_label.setText(
                tr("Render: {ms} ms", ms=f"{seconds * 1000.0:.0f}")
            )

    def _on_send_finished(self, layer: int) -> None:
        """Report the layer created by Send to PhotoCraft."""
        self.status(tr("Sent to PhotoCraft as layer {layer}", layer=layer))

    def set_connection_state(self, state: str) -> None:
        """Show the PhotoCraft connection state compactly, with the full text in a tooltip."""
        self.connection_label.setText(f"● {tr(state)}")
        self.connection_label.setToolTip(
            tr("PhotoCraft: {state}", state=tr(state))
        )

    def _on_version_status(self, status: str, installed: str | None) -> None:
        """Warn once when the installed PhotoCraft version is untested."""
        if status != "untested" or self._version_warned:
            return
        self._version_warned = True
        self.version_label.setText(
            tr(
                "PhotoCraft {version} is not tested with Lattice Studio",
                version=installed or tr("unknown version"),
            )
        )

    # --- compact control handlers --------------------------------------------------

    def _on_dither_style_chosen(self, _index: int) -> None:
        """Offer the chosen style's algorithms and switch to its first one."""
        entries = self._dither_styles.get(str(self.dither_style_combo.current_data()), [])
        self.dither_algo_combo.set_items(entries)
        if entries:
            self._set_algorithm(entries[0][1])

    def _on_dither_algorithm_chosen(self, _index: int) -> None:
        """Adopt the algorithm selected in the short combo."""
        data = self.dither_algo_combo.current_data()
        if data:
            self._set_algorithm(str(data))

    def _set_algorithm(self, algorithm_id: str) -> None:
        """Set the dither algorithm, clear its params and refresh the expert panel."""
        self.spec.algorithm_id = algorithm_id
        self.spec.algorithm_params = {}
        if self.spec.palette is None:
            self.spec.palette = PaletteSpec(source="builtin", name=DITHER_DEFAULT_PALETTE)
        self._on_base_changed(rebuild_panels=True)

    def _on_dither_palette_chosen(self, _index: int) -> None:
        """Switch to the chosen built-in palette."""
        self._set_palette(str(self.dither_palette_combo.current_data()))

    def _on_dither_renderer_chosen(self, _index: int) -> None:
        """Adopt the generative renderer chosen in the short Renderer combo."""
        data = self.dither_renderer_combo.currentData()
        if not data:
            return
        renderer = str(data)
        self.spec.renderer = renderer
        self.spec.renderer_style = dict(defaults_for(renderer))
        self._on_base_changed(rebuild_panels=True)

    def _on_simple_algo_params(self) -> None:
        """Write the compact algorithm form into the spec's algorithm parameters."""
        if self._restoring_state:
            return
        specs = self.simple_algo_params.specs()
        values = dict(self.simple_algo_params.values())
        defaults = {spec.id: spec.default for spec in specs}
        self.spec.algorithm_params = {
            key: value for key, value in values.items() if value != defaults.get(key)
        }
        self.algorithm_panel.param_form.set_values(values)
        self._on_base_changed(rebuild_panels=False)

    def _extract_palette_now(self) -> None:
        """Extract the colours of the loaded image in one click and adopt them at once."""
        image = self.prepared_source if self.prepared_source is not None else self.source
        if image is None:
            self.status(tr("Load an image before extracting a palette."))
            return
        count = int(self.simple_extract_k.value())
        try:
            # A 4-channel proxy would crash the reshape(-1, 3) of extract_palette (or,
            # when the pixel count happens to divide by 3, mix the alpha bytes into the
            # colours): only the active pixels vote, never the transparent background.
            proxy = preview_proxy(image)
            palette = extract_palette(active_rgb_pixels(proxy), count, "kmeans")
            colors = hex_list(palette)
        except (ValueError, MemoryError) as exc:
            self.status(tr("Cannot extract the palette: {error}", error=str(exc)))
            return
        previous = self.spec.palette or PaletteSpec()
        self.spec.palette = PaletteSpec(
            source="custom",
            name=previous.name,
            colors=colors,
            extract_k=count,
            extract_method=str(previous.extract_method),
        )
        self._on_base_changed(rebuild_panels=True, coalesce=False)
        self.status(tr("Extracted {count} colours", count=len(colors)))

    def _materialized_palette(self) -> tuple[PaletteSpec, list[str]]:
        """Return the palette and its colours, with at least two editable entries."""
        palette = self.spec.palette
        if palette is None:
            palette = PaletteSpec(source="custom", name="custom")
        colors = [str(color) for color in _spec_palette_colors(palette)]
        while len(colors) < 2:
            colors.append("#FFFFFF" if colors else "#000000")
        return palette, colors

    def _adopt_custom_colors(
        self, colors: list[str], palette: PaletteSpec, *, coalesce: bool,
    ) -> None:
        """Install colors as a Custom palette and refresh the document live."""
        self.spec.palette = PaletteSpec(
            source="custom",
            name=palette.name,
            colors=list(colors),
            extract_k=int(palette.extract_k),
            extract_method=str(palette.extract_method),
        )
        self._on_base_changed(rebuild_panels=True, coalesce=coalesce)

    def _on_swatch_edited(self, index: int, color: str) -> None:
        """Edit one swatch on the fly, materialising a built-in palette into a custom one."""
        if self.spec.palette is None:
            return
        palette, colors = self._materialized_palette()
        if not 0 <= index < len(colors):
            return
        normalized = normalize_hex(color)
        if normalized is None or normalized == "transparent":
            return
        colors[index] = normalized
        self._adopt_custom_colors(colors, palette, coalesce=True)

    def _on_swatch_added(self, color: str) -> None:
        """Append one colour to the editable palette."""
        if self.spec.palette is None:
            return
        normalized = normalize_hex(color)
        if normalized is None or normalized == "transparent":
            return
        palette, colors = self._materialized_palette()
        colors.append(normalized)
        self._adopt_custom_colors(colors, palette, coalesce=False)

    def _on_swatch_removed(self, index: int) -> None:
        """Drop one colour from the editable palette, never below two colours."""
        if self.spec.palette is None:
            return
        palette, colors = self._materialized_palette()
        if len(colors) <= 2 or not 0 <= index < len(colors):
            return
        del colors[index]
        self._adopt_custom_colors(colors, palette, coalesce=False)

    def _on_glyph_category_chosen(self, _index: int) -> None:
        """Fill the Character set combo with the ramps of the chosen category."""
        data = self.glyph_category_combo.current_data()
        if not data:
            return
        try:
            category = self._glyph_catalogue.category(str(data))
        except KeyError:
            return
        self.glyph_set_combo.set_items(
            (entry.name, entry.id) for entry in category.ramps
        )
        if category.ramps:
            self._set_glyph_ramp(category.ramps[0].id)

    def _on_glyph_set_chosen(self, _index: int) -> None:
        """Adopt the chosen glyph ramp into the renderer style."""
        data = self.glyph_set_combo.current_data()
        if data:
            self._set_glyph_ramp(str(data))

    def _set_glyph_ramp(self, ramp_id: str) -> None:
        """Write the glyph ramp of ramp_id into the renderer style."""
        if self.spec.renderer != GLYPH_CATALOGUE_RENDERER:
            return
        try:
            entry = self._glyph_catalogue.get(ramp_id)
        except KeyError:
            return
        style = dict(self.spec.renderer_style)
        style["ramp"] = entry.ramp
        self.spec.renderer_style = style
        self._on_base_changed(rebuild_panels=False)

    def _on_glyph_inject(self, text: str) -> None:
        """Draw the typed characters instead of the ramp, live."""
        style = dict(self.spec.renderer_style)
        if text:
            style["inject"] = text
        else:
            style.pop("inject", None)
        self.spec.renderer_style = style
        self._on_base_changed(rebuild_panels=False)

    def _on_glyph_font_chosen(self, _index: int) -> None:
        """Adopt the installed font chosen for the glyph renderer."""
        data = self.glyph_font_combo.currentData()
        style = dict(self.spec.renderer_style)
        if data:
            style["font"] = str(data)
        else:
            style.pop("font", None)
        self.spec.renderer_style = style
        self._on_base_changed(rebuild_panels=False)

    def _on_glyph_use_palette(self, checked: bool) -> None:
        """Switch the glyph renderer between cell colours and plain ink."""
        style = dict(self.spec.renderer_style)
        style["mode"] = "fg_colour" if checked else "mono"
        self.spec.renderer_style = style
        self._on_base_changed(rebuild_panels=False)

    def _on_glyph_switch(self, key: str, checked: bool) -> None:
        """Write one of the glyph toggles into the renderer style."""
        style = dict(self.spec.renderer_style)
        style[key] = bool(checked)
        if key == "edges":
            style.setdefault("edge_threshold", 0.25)
        self.spec.renderer_style = style
        self._on_base_changed(rebuild_panels=False)

    def _on_glyph_edge_threshold(self, value: int) -> None:
        """Write the edge threshold, shown as 5 to 95 hundredths."""
        style = dict(self.spec.renderer_style)
        style["edge_threshold"] = round(float(value) / 100.0, 4)
        self.spec.renderer_style = style
        self._on_base_changed(rebuild_panels=False)

    def _edit_glyph_colour(self, key: str) -> None:
        """Open the colour wheel on the glyph Background or Ink chip."""
        style = self.spec.renderer_style or {}
        anchor = self.glyph_bg_chip if key == "bg" else self.glyph_fg_chip
        initial = str(style.get(key) or ("#FFFFFF" if key == "bg" else "#000000"))
        popover = self._glyph_popovers.get(key)
        if popover is None:
            popover = ColorWheelPopover(self)
            popover.color_changed.connect(
                lambda colour, chip_key=key: self._on_glyph_colour(chip_key, colour)
            )
            self._glyph_popovers[key] = popover
        popover.open_for(
            anchor,
            initial,
            allow_transparent=key == "bg" and self.spec.renderer == GLYPH_CATALOGUE_RENDERER,
        )

    def _on_glyph_colour(self, key: str, color: str) -> None:
        """Write the Background or Ink colour into the renderer style, live."""
        normalized = normalize_hex(color)
        if normalized is None:
            return
        style = dict(self.spec.renderer_style)
        style[key] = normalized
        self.spec.renderer_style = style
        self._on_base_changed(rebuild_panels=False)

    def _on_glyph_style_chosen(self, _index: int) -> None:
        """Show the chosen style's renderers and switch to its first one."""
        style = self.glyph_style_combo.current_data()
        self._fill_glyph_renderers(style)
        names = dict(GLYPH_STYLES).get(str(style), ())
        if names and self.spec.renderer not in names:
            self._set_renderer(names[0])

    def _on_glyph_renderer_chosen(self, _index: int) -> None:
        """Adopt the renderer selected in the short combo."""
        data = self.glyph_renderer_combo.current_data()
        if data:
            self._set_renderer(str(data))

    def _set_renderer(self, renderer: str) -> None:
        """Set the glyph renderer and its defaults, then refresh the expert panel."""
        if renderer not in list_renderers():
            return
        if renderer == GLYPH_DEFAULT_RENDERER:
            style = _default_glyph_look()
        else:
            style = dict(defaults_for(renderer))
        self.spec.renderer = renderer
        self.spec.renderer_style = style
        if self.spec.algorithm_id is None:
            self.spec.algorithm_id = DITHER_DEFAULT_ALGORITHM
        if self.spec.palette is None:
            self.spec.palette = PaletteSpec(source="builtin", name=GLYPH_LOOK_PALETTE)
        self._on_base_changed(rebuild_panels=True)

    def _on_glyph_palette_chosen(self, _index: int) -> None:
        """Switch to the chosen built-in palette."""
        self._set_palette(str(self.glyph_palette_combo.current_data()))

    def _set_palette(self, name: str) -> None:
        """Set a built-in palette in the one spec."""
        self.spec.palette = PaletteSpec(source="builtin", name=name)
        self._on_base_changed(rebuild_panels=True)

    def _on_dither_slider(self, field: str, value: int) -> None:
        """Write one Dither Adjust slider into the spec."""
        if field == "pixel_size":
            self.spec.pixel_size = int(value)
        elif field == "gamma":
            self.spec.gamma = _MIDTONES[1](value)
        else:
            setattr(self.spec, field, TONE[1](value))
        self._on_base_changed(rebuild_panels=False)

    def _on_glyph_slider(self, field: str, value: int) -> None:
        """Write one Glyph Adjust slider into the spec, or its renderer option."""
        if field == "pixel_size":
            self.spec.pixel_size = int(value)
        elif field == "gamma":
            self.spec.gamma = _MIDTONES[1](value)
        elif field == "threshold":
            self._set_threshold(PERCENT[1](value))
            return
        elif field == "offset":
            style = dict(self.spec.renderer_style)
            style["offset"] = round(TONE[1](value), 4)
            self.spec.renderer_style = style
        else:
            setattr(self.spec, field, TONE[1](value))
        self._on_base_changed(rebuild_panels=False)

    def _set_threshold(self, value: float) -> None:
        """Write the current renderer's threshold option and refresh."""
        if self._threshold_spec() is None:
            return
        style = dict(self.spec.renderer_style)
        style["threshold"] = round(float(value), 4)
        self.spec.renderer_style = style
        self._on_base_changed(rebuild_panels=False)

    def _on_glitch_slider(self, field: str, value: int) -> None:
        """Write one Glitch tone slider into the spec."""
        setattr(self.spec, field, TONE[1](value))
        self._on_base_changed(rebuild_panels=False)

    def _reset_adjust(self, key: str) -> None:
        """Put the Adjust sliders of one section back to neutral."""
        self.spec.brightness = self.spec.contrast = self.spec.saturation = 0.0
        self.spec.gamma = 1.0
        if key == "glyph_adjust":
            self._set_threshold(0.5)
            style = dict(self.spec.renderer_style)
            style["offset"] = 0.0
            self.spec.renderer_style = style
        self._on_base_changed(rebuild_panels=False)

    def _on_base_changed(self, *, rebuild_panels: bool, coalesce: bool = True) -> None:
        """Adopt a base-setting change: record it, show it and request a preview."""
        if self._restoring_state:
            return
        if rebuild_panels:
            self._sync_all()
        elif self.spec.palette is not None:
            self.algorithm_panel.load_from(self.spec)
            self.palette_panel.load_from(self.spec)
            try:
                self.renderer_panel.set_renderer(
                    self.spec.renderer, dict(self.spec.renderer_style)
                )
            except ValueError:
                LOGGER.warning("unknown renderer %r", self.spec.renderer)
        self._sync_compact()
        self.indicator.pipeline_changed()
        self._mark_look_modified()
        self._record_state(coalesce=coalesce)
        self._request_preview()

    # --- expert panel handlers -----------------------------------------------------

    def _on_expert_changed(self, panel: str) -> None:
        """Adopt one expert panel edit into the shared spec."""
        if self._restoring_state:
            return
        if panel == "algorithm":
            if self._mode == "glitch" or self.spec.palette is None:
                return
            self.algorithm_panel.apply_to(self.spec)
        elif panel == "palette":
            if self._mode == "glitch" or self.spec.palette is None:
                return
            self.palette_panel.apply_to(self.spec)
        elif panel == "renderer":
            self.spec.renderer = self.renderer_panel.current()
            self.spec.renderer_style = self.renderer_panel.style_options()
            # The Renderer tab can leave the base mode lying: a glyph renderer has to show
            # the Glyph controls, a continuous one has to leave them.
            self._adopt_renderer_mode()
        elif panel == "effects":
            self.effect_stack = self.effects_expert.stack()
            self.effect_rows.load(self.effect_stack, self.mask_panel.mask_ids())
            self._refresh_seed_panel()
        self._sync_compact()
        self.indicator.pipeline_changed()
        self._mark_look_modified()
        self._record_state(coalesce=True)
        self._request_preview()

    def _adopt_renderer_mode(self) -> None:
        """Move the base mode to the one the current renderer belongs to, coherently."""
        renderer = self.spec.renderer
        if renderer in GLYPH_RENDERERS:
            target = "glyph"
        elif self._mode == "glyph":
            quantised = self.spec.algorithm_id is not None and self.spec.palette is not None
            target = "dither" if quantised else "glitch"
        else:
            return
        if target == self._mode:
            return
        self._remember_look(self._mode)
        self._mode = target
        if target == "glyph":
            if self.spec.algorithm_id is None:
                self.spec.algorithm_id = DITHER_DEFAULT_ALGORITHM
            if self.spec.palette is None:
                self.spec.palette = _glyph_palette(None)
            if not self.spec.renderer_style:
                self.spec.renderer_style = _default_glyph_look()
        elif target == "glitch":
            self.spec.algorithm_id = None
            self.spec.algorithm_params = {}
            self.spec.palette = None
            self.spec.renderer = "pixel"
            self.spec.renderer_style = {}
        self._remember_look(target)
        self._apply_mode_ui(target)
        self._sync_all()
        self._settings.setValue(MODE_KEY, target)
        self.status(tr("Mode: {mode}", mode=mode_title(target)))

    def _on_ramp_chosen(self, ramp_id: str) -> None:
        """Copy the ramp chosen in the glyph browser into the glyph_ramp option."""
        try:
            ramp = self.glyph_browser.catalogue().get(ramp_id).ramp
        except KeyError:
            self.status(tr("Unknown ramp: {name}", name=ramp_id))
            return
        # Start from the Script Slayer defaults, then keep whatever the current glyph look
        # already sets: coming from Glitch, {} would otherwise render black on white.
        style = _default_glyph_look()
        style.update(dict(self.spec.renderer_style))
        style["ramp"] = ramp
        self.spec.renderer = GLYPH_DEFAULT_RENDERER
        self.spec.renderer_style = style
        if self.spec.algorithm_id is None:
            self.spec.algorithm_id = DITHER_DEFAULT_ALGORITHM
        if self.spec.palette is None:
            self.spec.palette = PaletteSpec(source="builtin", name=GLYPH_LOOK_PALETTE)
        # Picking a ramp writes a glyph renderer, so the document is a Glyph document:
        # staying in Glitch while rendering glyphs would leave the mode bar lying.
        self._adopt_renderer_mode()
        self._on_base_changed(rebuild_panels=True)

    def _refresh_seed_panel(self) -> None:
        """Show the seed and the per-slot locks."""
        self.seed_panel.set_seed(self.controller.seed)
        self.seed_panel.set_modules(self.effect_stack.effect_ids(), self.controller.locked())

    def reroll(self) -> None:
        """Reroll the global seed; locked modules keep their streams."""
        self.controller.reroll()
        self.spec.seed = self.controller.seed
        self._refresh_seed_panel()
        self.indicator.pipeline_changed()
        self._mark_look_modified()
        self._record_state()
        self._request_preview()
        self.status(tr("Seed {seed}", seed=self.controller.seed))

    def set_seed(self, seed: int) -> None:
        """Adopt an explicit global seed, keeping the current locks."""
        self.controller.reroll(int(seed))
        self.spec.seed = self.controller.seed
        self._refresh_seed_panel()
        self.indicator.pipeline_changed()
        self._mark_look_modified()
        self._record_state()
        self._request_preview()

    def toggle_lock(self, module: int, locked: bool) -> None:
        """Freeze or release one module's stream."""
        if locked:
            self.controller.lock(module)
        else:
            self.controller.unlock(module)
        self._refresh_seed_panel()
        self._mark_look_modified()
        self._record_state()
        self._request_preview()

    def _on_masks_changed(self) -> None:
        """Offer the mask ids to the expert stack and refresh the preview."""
        if self._restoring_state:
            return
        self._masks_dirty = True
        self.effects_expert.set_mask_ids(self.mask_panel.mask_ids())
        self._mark_look_modified()
        self._record_state()
        self._request_preview()

    def _add_effect(self, effect_id: str) -> None:
        """Append one effect to the shared stack."""
        try:
            self.effect_stack.add(effect_id, starter_params(effect_id))
        except KeyError:
            self.status(tr("Unknown effect: {name}", name=effect_id))
            return
        self.effects_expert.load(self.effect_stack, self.mask_panel.mask_ids())
        self.effect_rows.load(self.effect_stack, self.mask_panel.mask_ids())
        self._refresh_seed_panel()
        self.indicator.pipeline_changed()
        self._mark_look_modified()
        self._record_state()
        self._request_preview()

    def _on_row_params(self, index: int, params: dict) -> None:
        """Merge one card edit into its slot."""
        merged = dict(self.effect_stack.params_of(index))
        merged.update(params)
        self.effect_stack.set_params(index, merged)
        # Reload the cards so every slider and every active_when visibility follows
        # the new values at once (a 45 degrees quick angle, an NTSC preset, ...).
        self.effect_rows.load(self.effect_stack, self.mask_panel.mask_ids())
        self.effects_expert.refresh()
        self.indicator.pipeline_changed()
        self._mark_look_modified()
        self._record_state(coalesce=True)
        self._request_preview()

    def _on_row_enabled(self, index: int, enabled: bool) -> None:
        """Switch one slot on or off."""
        self.effect_stack.set_enabled(index, enabled)
        self.effects_expert.refresh()
        self.indicator.pipeline_changed()
        self._mark_look_modified()
        self._record_state()
        self._request_preview()

    def _on_row_removed(self, index: int) -> None:
        """Drop one slot from the shared stack."""
        self.effect_stack.remove(index)
        self.effects_expert.load(self.effect_stack, self.mask_panel.mask_ids())
        self.effect_rows.load(self.effect_stack, self.mask_panel.mask_ids())
        self._refresh_seed_panel()
        self.indicator.pipeline_changed()
        self._mark_look_modified()
        self._record_state()
        self._request_preview()

    def _on_row_moved(self, from_index: int, to_index: int) -> None:
        """Reorder one slot, from a card arrow or a drag onto another card."""
        count = len(self.effect_stack)
        if from_index == to_index or not 0 <= from_index < count or not 0 <= to_index < count:
            return
        try:
            self.effect_stack.move(from_index, to_index)
        except IndexError:
            return
        self.effects_expert.load(self.effect_stack, self.mask_panel.mask_ids())
        self.effect_rows.load(self.effect_stack, self.mask_panel.mask_ids())
        self._refresh_seed_panel()
        self.indicator.pipeline_changed()
        self._mark_look_modified()
        self._record_state()
        self._request_preview()

    def _on_row_mask_changed(self, index: int, mask_id: object) -> None:
        """Assign the mask chosen on one card to its slot."""
        if not 0 <= index < len(self.effect_stack):
            return
        self.effect_stack.set_mask(index, None if mask_id is None else str(mask_id))
        self.effects_expert.load(self.effect_stack, self.mask_panel.mask_ids())
        self.effect_rows.load(self.effect_stack, self.mask_panel.mask_ids())
        self.indicator.pipeline_changed()
        self._mark_look_modified()
        self._record_state()
        self._request_preview()

    def _open_masks_tab(self) -> None:
        """Expand Advanced and jump straight to the Masks tab."""
        self.section_advanced.set_expanded(True)
        self.advanced_tabs.setCurrentWidget(self.mask_panel)
        self.mask_panel.setFocus()

    # --- undo, snapshots and generation --------------------------------------------

    def _mask_snapshots(self) -> dict[str, _ImageSnapshot]:
        """Return one shared snapshot per mask plane, copying only a plane that changed.

        ``MaskPanel`` paints into its plane in place, so a snapshot cannot simply point at
        the live array. The cache compares the live object and a content digest: as long as
        the plane did not change, every capture reuses the same snapshot, and a paint costs
        one copy of one single-channel plane, never one copy per history entry.
        """
        planes = self.mask_panel.planes()
        snapshots: dict[str, _ImageSnapshot] = {}
        for mask_id, plane in planes.items():
            cached = self._mask_cache.get(mask_id)
            digest = _plane_digest(plane) if self._masks_dirty else None
            if cached is not None and cached[0] == id(plane) and (
                digest is None or cached[1] == digest
            ):
                snapshots[mask_id] = cached[2]
                continue
            self._mask_revision += 1
            snapshot = _ImageSnapshot(np.array(plane, copy=True), self._mask_revision)
            self._mask_cache[mask_id] = (id(plane), digest or b"", snapshot)
            snapshots[mask_id] = snapshot
        for mask_id in tuple(self._mask_cache):
            if mask_id not in planes:
                del self._mask_cache[mask_id]
        self._masks_dirty = False
        return snapshots

    def _set_mask_planes(self, planes: dict[str, Image]) -> None:
        """Replace the whole mask set and invalidate the shared plane snapshots."""
        self.mask_panel.set_planes(planes)
        self._mask_cache.clear()
        self._masks_dirty = True

    def _capture_state(self) -> _StudioState:
        """Return an immutable snapshot of the whole studio document, copying no image."""
        self._sync_spec_stack()
        locked = {
            module: self.controller.module_seed_for(module)
            for module in self.controller.locked()
        }
        return _StudioState(
            spec=copy.deepcopy(self.spec),
            slots=self.effect_stack.slots(),
            seed=self.controller.seed,
            locked_streams=locked,
            mode=self._mode,
            source_snap=_ImageSnapshot(self.source, self._source_revision),
            original_snap=_ImageSnapshot(self.original_source, self._original_revision),
            masks=self._mask_snapshots(),
            source_path=self.source_path,
            active_look_id=self._active_look_id,
            active_look_name=self._active_look_name,
            active_look_modified=self._active_look_modified,
        )

    def _record_state(self, *, coalesce: bool = False) -> None:
        """Push the current document onto the undo stack unless history is being restored."""
        if self._restoring_state:
            return
        self.undo_stack.push(self._capture_state(), coalesce=coalesce)
        self._update_undo_actions()

    def _restore_state(self, state: _StudioState) -> None:
        """Restore a captured document, image and masks included, without a new entry."""
        self._restoring_state = True
        try:
            self.spec = copy.deepcopy(state.spec)
            self.source = state.source_snap.array
            self.original_source = state.original_snap.array
            self.source_path = state.source_path
            self._source_revision = state.source_snap.revision
            self._original_revision = state.original_snap.revision
            planes = {
                key: snapshot.array
                for key, snapshot in state.masks.items()
                if snapshot.array is not None
            }
            self._set_mask_planes(planes)
            for key, snapshot in state.masks.items():
                live = self.mask_panel.planes().get(key)
                if live is not None and snapshot.array is not None:
                    self._mask_cache[key] = (id(live), _plane_digest(live), snapshot)
            valid = set(self.mask_panel.mask_ids())
            slots = [
                EffectSlot(
                    copy.deepcopy(slot.instance),
                    slot.mask_id if slot.mask_id in valid else None,
                )
                for slot in state.slots
            ]
            self.effect_stack = EffectStack(slots)
            self.controller = _seed_controller(state.seed, state.locked_streams)
            self._mode = state.mode
            # Rebuild the prepared source: the pixels just came back, but the conditioning
            # switches may differ from the ones used when this state was captured.
            self._refresh_source()
            self._apply_mode_ui(state.mode)
            self._sync_all()
            self._update_source_ui()
        finally:
            self._restoring_state = False
        # The active look and its modified badge travel with the history entry, so an
        # undo after applying a look restores exactly the previous look and badge.
        self._active_look_id = state.active_look_id
        self._active_look_name = state.active_look_name
        self._set_look_modified(state.active_look_modified)
        self._update_active_look_bar()
        self.looks_drawer.set_active_look(self._active_look_id)
        self._update_undo_actions()
        self._update_bake_actions()

    def _update_undo_actions(self) -> None:
        """Enable Undo and Redo only when history can step that way."""
        self.actions["undo"].setEnabled(self.undo_stack.can_undo())
        self.actions["redo"].setEnabled(self.undo_stack.can_redo())

    def undo(self) -> bool:
        """Step the document back one history entry."""
        state = self.undo_stack.undo()
        if state is None:
            self.status(tr("Nothing to undo"))
            self._update_undo_actions()
            return False
        self._restore_state(state)
        return True

    def redo(self) -> bool:
        """Step the document forward one history entry."""
        state = self.undo_stack.redo()
        if state is None:
            self.status(tr("Nothing to redo"))
            self._update_undo_actions()
            return False
        self._restore_state(state)
        return True

    def take_snapshot(self, label: str | None = None) -> SnapshotItem:
        """Store the current document and preview thumbnail in the session snapshots."""
        self._sync_spec_stack()
        thumb = self.canvas.after_qimage()
        if thumb is None and self.prepared_source is not None:
            thumb = preview_proxy(self.prepared_source)
        metadata = {
            "slots": self.effect_stack.slots(),
            "seed": self.controller.seed,
            "locked_streams": {
                module: self.controller.module_seed_for(module)
                for module in self.controller.locked()
            },
            "mode": self._mode,
            # Masks travel with the snapshot, shared rather than copied, so restoring one
            # brings back the painted planes without multiplying their memory.
            "masks": self._mask_snapshots(),
        }
        item = self.snapshot_panel.add_snapshot(
            self.spec, thumb, label=label, metadata=metadata
        )
        self.status(tr("Saved {label}", label=item.label))
        return item

    def restore_snapshot(self, snapshot_id: int) -> bool:
        """Restore one stored snapshot onto the studio document."""
        item = self.snapshot_panel.store.get(snapshot_id)
        if item is None:
            return False
        slots = item.metadata.get("slots") or _stack_from_spec(item.spec).slots()
        state = _StudioState(
            spec=copy.deepcopy(item.spec),
            slots=copy.deepcopy(slots),
            seed=int(item.metadata.get("seed", item.spec.seed)),
            locked_streams={
                int(module): int(stream)
                for module, stream in item.metadata.get("locked_streams", {}).items()
            },
            mode=str(item.metadata.get("mode", _mode_for_spec(item.spec))),
            # A snapshot stores a look, not a new image: it restores the masks it carries
            # and leaves the document's own source in place.
            source_snap=_ImageSnapshot(self.source, self._source_revision),
            original_snap=_ImageSnapshot(self.original_source, self._original_revision),
            masks=dict(item.metadata.get("masks") or {}),
            source_path=self.source_path,
            # The document now wears the snapshot's settings: a look that was active
            # is still active, and flagged modified, since its settings just moved.
            active_look_id=self._active_look_id,
            active_look_name=self._active_look_name,
            active_look_modified=self._active_look_id is not None,
        )
        self._restore_state(state)
        self._record_state()
        self.status(tr("Restored {label}", label=item.label))
        return True

    def _apply_generated_spec(self, generated: PipelineSpec, *, keep_masks: bool,
                              message: str) -> PipelineSpec:
        """Adopt a Mutate or Randomize result, keeping the stack shape and masks coherent."""
        previous = self.effect_stack.slots()
        slots = [
            EffectSlot(
                copy.deepcopy(instance),
                previous[index].mask_id
                if keep_masks
                and index < len(previous)
                and previous[index].instance.effect_id == instance.effect_id
                else None,
            )
            for index, instance in enumerate(generated.post_effects)
        ]
        self._restoring_state = True
        try:
            self.spec = generated
            self.effect_stack = EffectStack(slots)
            self.controller.reroll(generated.seed)
            if self._mode == "dither":
                self.spec.algorithm_id = self.spec.algorithm_id or DITHER_DEFAULT_ALGORITHM
                self.spec.palette = self.spec.palette or PaletteSpec(
                    source="builtin", name=DITHER_DEFAULT_PALETTE
                )
                if self.spec.renderer not in {"pixel", "placed", "plotter", "stroke"}:
                    self.spec.renderer = "pixel"
                    self.spec.renderer_style = {}
            elif self._mode == "glyph":
                self.spec.algorithm_id = self.spec.algorithm_id or DITHER_DEFAULT_ALGORITHM
                self.spec.palette = self.spec.palette or PaletteSpec(
                    source="builtin", name=GLYPH_DEFAULT_PALETTE
                )
                if self.spec.renderer not in set(GLYPH_RENDERERS):
                    self.spec.renderer = GLYPH_DEFAULT_RENDERER
                    self.spec.renderer_style = dict(defaults_for(self.spec.renderer))
            else:
                self.spec.algorithm_id = None
                self.spec.palette = None
                self.spec.renderer = "pixel"
                self.spec.renderer_style = {}
            self._sync_all()
        finally:
            self._restoring_state = False
        self.indicator.pipeline_changed()
        self._mark_look_modified()
        self._record_state()
        self._request_preview()
        self.status(message)
        return copy.deepcopy(self.spec)

    def mutate(self, rng: np.random.Generator | int | None = None) -> PipelineSpec:
        """Apply a smart, undoable variation to the current base mode."""
        self._sync_spec_stack()
        generator = self._mutate_rng if rng is None else rng
        if self._mode == "glyph":
            generated = mutate_glyph(self.spec, generator)
        elif self._mode == "glitch":
            generated = mutate_glitch(self.spec, generator)
        else:
            generated = mutate_dither(self.spec, generator)
        return self._apply_generated_spec(
            generated, keep_masks=True, message=tr("Vary")
        )

    def randomize(self, rng: np.random.Generator | int | None = None) -> PipelineSpec:
        """Draw a wholly new, undoable look for the current base mode."""
        self._sync_spec_stack()
        generator = self._mutate_rng if rng is None else rng
        if self._mode == "glyph":
            generated = randomize_glyph(self.spec, generator)
        elif self._mode == "glitch":
            generated = randomize_glitch(self.spec, generator)
        else:
            generated = randomize_dither(self.spec, generator)
        return self._apply_generated_spec(
            generated, keep_masks=False, message=tr("Randomize")
        )

    # --- source, bake and restore --------------------------------------------------

    def _prepare_source(self, image: Image | None) -> Image | None:
        """Run the optional grid preparation and descreen pass on the source.

        The two passes are independent: the grid snap only runs when a lattice is
        detected with enough confidence, but descreen always runs when it is checked,
        whatever the grid detection says about the image.
        """
        if image is None:
            return None
        prepare = self.actions["prepare_source"].isChecked()
        screen = self.actions["descreen"].isChecked()
        if not prepare and not screen:
            self.grid_label.clear()
            return image
        out = image
        if prepare:
            cell_w, cell_h, offset_x, offset_y, confidence = detect_grid(image)
            if confidence >= MIN_GRID_CONFIDENCE:
                self.grid_label.setText(
                    tr(GRID_FOUND, cell_w=cell_w, cell_h=cell_h, confidence=confidence)
                )
                out = snap_to_grid(out, (cell_w, cell_h, offset_x, offset_y))
            else:
                self.grid_label.setText(tr(GRID_MISSING, confidence=confidence))
        else:
            self.grid_label.clear()
        if screen:
            out = descreen(out)
        return np.ascontiguousarray(out, dtype=np.float32)

    def _on_prepare_toggled(self, _checked: bool = False) -> None:
        """Recompute the prepared source after a conditioning switch changed."""
        if self.source is not None:
            self._refresh_source()
            # The prepared pixels changed: bump the revision so the drawer thumbnails
            # are recomputed on the corrected source, not on the stale ones.
            self._source_revision += 1
            self._update_source_ui(republish=True)

    def _refresh_source(self) -> None:
        """Recompute the prepared source after the source or its conditioning changed."""
        self.prepared_source = self._prepare_source(self.source)

    def _update_source_ui(self, *, republish: bool = True) -> None:
        """Show the current source in the canvas, mask and palette panels, bottom bar."""
        prepared = self.prepared_source
        self.mask_panel.set_source(prepared)
        # Extract reads this image: without it the Palette expert's button never worked.
        # An RGBA source is handed over as is: the panel filters the active pixels at
        # extraction time, so compositing on white would only add a parasite colour.
        if prepared is not None:
            self.palette_panel.set_source_image(prepared)
        self.canvas.set_original(None if prepared is None else preview_proxy(prepared))
        self.stack.setCurrentWidget(self.canvas if prepared is not None else self.empty)
        self.indicator.set_image_loaded(prepared is not None)
        self.bottom_bar.set_file(
            "" if self.source_path is None else self.source_path.name
        )
        self._update_bake_actions()
        # The drawer renders every look on the current source, so it follows the same
        # revision and device pixel ratio as the canvas.
        self.looks_drawer.set_source(
            self.prepared_source, self._source_revision, self.devicePixelRatioF()
        )
        if republish:
            self.source_changed.emit(prepared)
        self._request_preview()

    def _update_bake_actions(self) -> None:
        """Enable Bake and Restore only when they can act, never during a bake."""
        can_bake = self.source is not None and not self._baking
        self.actions["bake_source"].setEnabled(can_bake)
        self.actions["restore_original"].setEnabled(self.original_source is not None)
        bake_button = getattr(self.inspector, "bake_button", None)
        if bake_button is not None:
            bake_button.setEnabled(can_bake)

    def set_source(self, image: Image | None, path: Path | None = None, *,
                   keep_original: bool = False) -> bool:
        """Adopt image as the document source, refusing an oversized one honestly."""
        if image is not None:
            message = oversize_message(np.shape(image))
            if message is not None:
                self.report(message)
                return False
            # The document owns its pixels: a fresh contiguous array means no caller and no
            # snapshot can ever see this plane change under it.
            image = np.array(image, dtype=np.float32, order="C", copy=True)
            if not keep_original:
                self.original_source = np.array(image, copy=True)
                self._original_revision += 1
        self.source = image
        self._source_revision += 1
        self.prepared_source = self._prepare_source(image)
        self.source_path = path if image is not None else None
        if image is None:
            self.original_source = None
            self._original_revision += 1
        self._update_source_ui()
        return True

    def receive_image(
        self, image: RGB8 | RGBA8 | Image, *, source_label: str | None = None
    ) -> bool:
        """Adopt an in-memory image non-destructively and refresh the preview.

        RGBA is accepted in its float32 straight-alpha document form (the bridge returns
        that); the legacy uint8 input contract stays RGB, so a stray 4-channel uint8
        buffer is still refused as an invalid format.
        """
        array = np.asarray(image)
        if (
            array.ndim != 3
            or array.shape[2] not in (3, 4)
            or array.shape[0] <= 0
            or array.shape[1] <= 0
            or (array.shape[2] == 4 and array.dtype == np.uint8)
        ):
            self.status(tr("Invalid image format."))
            return False
        if oversize_message(array.shape) is not None:
            height, width = int(array.shape[0]), int(array.shape[1])
            self.status(
                tr(
                    "Image is {width}×{height} px, above the {limit} px limit.",
                    width=width, height=height, limit=MAX_SOURCE_SIDE,
                )
            )
            return False
        if array.dtype == np.uint8:
            converted = np.ascontiguousarray(
                array.astype(np.float32) / np.float32(255.0), dtype=np.float32
            )
        else:
            cleaned = np.nan_to_num(
                array.astype(np.float32, copy=False), nan=0.0, posinf=1.0, neginf=0.0
            )
            converted = np.ascontiguousarray(np.clip(cleaned, 0.0, 1.0), dtype=np.float32)
        if not self.set_source(converted, None):
            return False
        if source_label:
            self.status(tr("Received from {source}", source=source_label))
        self._record_state()
        return True

    def open_dialog(self) -> None:
        """Ask for an image file and open it."""
        path = self._ask_path(tr("Open image"), "image_dir", "", IMAGE_FILTER, save=False)
        if path is not None:
            self.open_path(path)

    def open_path(self, path: str | Path) -> bool:
        """Load path into the document; return True when it became the source."""
        try:
            image = load_image(Path(path), preserve_alpha=True)
        except Exception as exc:  # noqa: BLE001 - report unreadable files cleanly
            self.report(str(exc))
            return False
        if not self.set_source(image, Path(path)):
            return False
        self._record_state()
        self.status(tr("Opened {name}", name=Path(path).name))
        return True

    def render_current_full(self) -> RGB8 | RGBA8 | None:
        """Render the current pipeline at full resolution, or return None without a source."""
        prepared = self.prepared_source if self.prepared_source is not None else self.source
        if prepared is None:
            self.status(tr("Load an image before sending."))
            return None
        self._sync_spec_stack()
        return render_studio_rgb8(
            prepared, copy.deepcopy(self.spec), context=self.render_context(), px_scale=1.0
        )

    def _render_spec_full(self, spec: PipelineSpec) -> RGB8:
        """Render spec at full resolution for the shared export dialog."""
        prepared = self.prepared_source if self.prepared_source is not None else self.source
        if prepared is None:
            raise ValueError(tr("Load an image before exporting."))
        return render_studio_rgb8(
            prepared, spec, context=self.render_context(), px_scale=1.0
        )

    def _render_context_signature(self) -> tuple:
        """Return a hashable fingerprint of the masks, streams and seed a render depends on."""
        context = self.render_context()
        planes = tuple(
            (mask_id, _plane_digest(plane))
            for mask_id, plane in sorted(context.masks.items())
        )
        return (tuple(context.mask_ids), planes, tuple(context.streams), context.seed)

    def _current_bake_token(self) -> tuple:
        """Return the bake token of the document as it is right now."""
        self._sync_spec_stack()
        return (
            self._source_revision,
            copy.deepcopy(self.spec),
            self._render_context_signature(),
        )

    def request_bake(self) -> bool:
        """Ask the worker thread to bake the current render into the source.

        The full-resolution render runs off the GUI thread, so the interface stays
        responsive: the bake actions are disabled and a wait cursor is shown until
        the worker answers with ``bake_ready`` or ``bake_failed``. The document is
        fingerprinted in ``_bake_token`` so a result that arrives after the document
        changed can be recognised as stale and dropped.
        """
        if self.worker is None or self.prepared_source is None or self._baking:
            return False
        self._baking = True
        self._update_bake_actions()
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        self.status(tr("Baking to source…"))
        self._bake_token = self._current_bake_token()
        self.bake_requested.emit(copy.deepcopy(self.spec), self.render_context())
        return True

    def _on_bake_ready(self, rendered: RGB8 | RGBA8) -> None:
        """Commit the render the worker baked, and lift the wait state.

        If the document changed while the bake was running (another source, other
        settings, other masks), the result is stale: it is dropped silently, without
        overwriting the newer image or the newer settings. The token is kept so a
        late duplicate of the same bake is dropped the same way.
        """
        QApplication.restoreOverrideCursor()
        self._baking = False
        self._update_bake_actions()
        token = self._bake_token
        if token is not None and token != self._current_bake_token():
            LOGGER.debug("ignoring a stale bake result")
            return
        self._bake_token = None
        self._commit_baked_image(rendered)

    def _on_bake_failed(self, message: str) -> None:
        """Report a bake that failed in the worker and lift the wait state."""
        QApplication.restoreOverrideCursor()
        self._baking = False
        self._bake_token = None
        self._update_bake_actions()
        self.report(tr("Cannot bake: {error}", error=message))
        if self.prepared_source is not None:
            # The bake had cancelled the pending preview: ask for a fresh one.
            self._request_preview()

    def bake_to_source(self) -> bool:
        """Synchronous bake, kept for scripts and tests: render on this thread, then commit."""
        try:
            rendered = self.render_current_full()
        except Exception as exc:  # noqa: BLE001 - a failed bake must leave the document intact
            self.report(tr("Cannot bake: {error}", error=str(exc)))
            return False
        if rendered is None:
            return False
        self._commit_baked_image(rendered)
        return True

    def _commit_baked_image(self, rendered: RGB8 | RGBA8) -> None:
        """Commit a full-resolution render into the source and clear its effects."""
        # The pre-bake document becomes the undo step, image, prepared source and masks
        # included, so Undo puts every pixel back exactly as it was.
        self._record_state()
        # Keep the base look of the mode we are leaving: Bake lands in Glitch, and a user
        # who comes back to Dither expects its algorithm, palette and cell size intact.
        self._remember_look(self._mode)
        self.source = np.ascontiguousarray(
            rendered.astype(np.float32) / np.float32(255.0), dtype=np.float32
        )
        self._source_revision += 1
        self._refresh_source()
        self.effect_stack = EffectStack()
        self.spec.post_effects = []
        # The render already includes every pre-effect, the blur and the level stretch.
        # Keeping them would apply them a second time on the baked pixels.
        self.spec.pre_effects = []
        self.spec.pre_blur = 0.0
        self.spec.auto_levels = False
        self.spec.brightness = self.spec.contrast = self.spec.saturation = 0.0
        self.spec.gamma = 1.0
        # The baked pixels are already the finished picture: returning to a quantising base
        # mode would dither them a second time, so the document lands in continuous Glitch.
        self.spec.algorithm_id = None
        self.spec.algorithm_params = {}
        self.spec.palette = None
        self.spec.renderer = "pixel"
        self.spec.renderer_style = {}
        self._mode = "glitch"
        self._restoring_state = True
        try:
            self._set_mask_planes({})
        finally:
            self._restoring_state = False
        # The baked pixels are a new, unnamed picture: no look is active anymore.
        self._set_active_look(None)
        self._apply_mode_ui("glitch")
        self._sync_all()
        self._update_source_ui()
        self._record_state()
        self.status(tr("Baked to source"))

    def restore_original_source(self) -> bool:
        """Bring back the image opened before any Bake."""
        if self.original_source is None:
            self.status(tr("No original image to restore."))
            return False
        self._record_state()
        if not self.set_source(self.original_source.copy(), self.source_path):
            return False
        self._record_state()
        self.status(tr("Restored the original image"))
        return True

    # --- looks drawer --------------------------------------------------------------

    def _reload_looks_catalogue(self) -> None:
        """Read the curated and user tiers again and install them in the drawer."""
        try:
            entries = load_all_looks(user_looks_dir())
        except (OSError, ValueError) as exc:
            LOGGER.warning("cannot read the look catalogue: %s", exc)
            entries = []
        self.looks_drawer.set_looks(entries)
        self.looks_drawer.set_source(
            self.prepared_source, self._source_revision, self.devicePixelRatioF()
        )
        self.looks_drawer.set_active_look(self._active_look_id)
        self._refresh_active_look()

    def _find_look_entry(self, look_id: str | None) -> LookEntry | None:
        """Return the catalogue entry of one id, or None when it vanished."""
        if look_id is None:
            return None
        for entry in self.looks_drawer.entries():
            if entry.id == look_id:
                return entry
        return None

    def _find_entry_by_path(self, path: Path) -> LookEntry | None:
        """Return the catalogue entry whose file is path, compared by resolved path.

        Never by display name: a user look named "Pocket Green" must not resolve to the
        curated look of the same name.
        """
        resolved = Path(path).resolve()
        for entry in self.looks_drawer.entries():
            if entry.path.resolve() == resolved:
                return entry
        return None

    def _entry_is_active(self, entry: LookEntry) -> bool:
        """Return True when entry is the active look, compared by resolved path."""
        active = self._find_look_entry(self._active_look_id)
        return active is not None and active.path.resolve() == entry.path.resolve()

    def _resolve_active_look(self, path: Path) -> None:
        """Mark the catalogue entry that owns path, or fall back to Custom look."""
        resolved = Path(path).resolve()
        for entry in self.looks_drawer.entries():
            if entry.path.resolve() == resolved:
                self._set_active_look(entry)
                return
        self._set_active_look(None)

    def _set_active_look(self, entry: LookEntry | None) -> None:
        """Show one look as active everywhere and clear its modified badge."""
        self._active_look_id = entry.id if entry is not None else None
        self._active_look_name = entry.name if entry is not None else None
        self._update_active_look_bar()
        self.looks_drawer.set_active_look(self._active_look_id)
        self._set_look_modified(False)

    def _refresh_active_look(self) -> None:
        """Keep the active marker coherent after the catalogue changed.

        The modified badge is deliberately left alone: reloading the catalogue is not
        an edit, so a CRUD on another look must not clear the active look's badge.
        """
        entry = self._find_look_entry(self._active_look_id)
        if entry is None:
            if self._active_look_id is not None:
                self._set_active_look(None)
            return
        self._active_look_id = entry.id
        self._active_look_name = entry.name
        self._update_active_look_bar()
        self.looks_drawer.set_active_look(self._active_look_id)

    def _update_active_look_bar(self) -> None:
        """Paint the active row from the current name, or Custom look."""
        name = self._active_look_name or tr("Custom look")
        self.active_look_label.setText(name)
        self.active_look_label.setToolTip(name)

    def _set_look_modified(self, modified: bool) -> None:
        """Show the modified badge only for a loaded look whose settings changed."""
        self._active_look_modified = bool(modified)
        self.active_look_modified_badge.setVisible(
            bool(modified and self._active_look_id is not None)
        )

    def _mark_look_modified(self) -> None:
        """Flag the active look as edited; a Custom look never shows the badge."""
        self._set_look_modified(True)

    def _apply_look_entry(self, entry: LookEntry) -> None:
        """Load one look from the drawer into the document."""
        if not self._load_preset_path(Path(entry.path)):
            return
        self._set_active_look(self._find_entry_by_path(entry.path) or entry)
        self.status(tr("Look: {name}", name=entry.name))

    def _open_look_save(self) -> None:
        """Open the drawer and its inline name field from the inspector Save button."""
        self._open_looks_drawer()
        self.looks_drawer.open_save_inline(self._active_look_name or "")

    def _current_preset(self):
        """Build the v3 preset of the current document, effects, seeds and masks included."""
        self._sync_spec_stack()
        preset = from_pipeline_spec(self.spec)
        preset.app = self._mode
        if len(self.effect_stack):
            pre = [
                entry for entry in preset.effects
                if entry.get("stage", "post") == "pre"
            ]
            entries = self.effect_stack.to_entries()
            for position, entry in enumerate(entries):
                if position in self.controller.locked():
                    entry["seed"] = int(self.controller.module_seed_for(position))
            preset.effects = pre + entries
        preset.seed = int(self.spec.seed)
        planes = self.mask_panel.planes()
        if planes:
            preset.masks = glitch_presets.to_preset(
                self.spec, stack=self.effect_stack, masks=planes
            ).masks
        return preset

    def _save_current_look(self, name: str) -> None:
        """Write the current document as a new user look and mark it active."""
        try:
            payload = json.loads(preset_to_json(self._current_preset()))
            entry = save_user_look(name, payload, directory=user_looks_dir())
        except (OSError, ValueError) as exc:
            self.report(tr("Cannot save look: {error}", error=str(exc)))
            return
        self._reload_looks_catalogue()
        saved = self._find_entry_by_path(entry.path) or entry
        self._set_active_look(saved)
        self.status(tr("Saved look {name}", name=saved.name))

    def _update_look_entry(self, entry: LookEntry) -> None:
        """Overwrite one user look with the current document, in its own file."""
        try:
            payload = json.loads(preset_to_json(self._current_preset()))
            updated = update_user_look(entry, payload)
        except (OSError, ValueError, PermissionError) as exc:
            self.report(tr("Cannot update look: {error}", error=str(exc)))
            return
        self._reload_looks_catalogue()
        # Updating another look must not touch the active one: its id and its
        # modified badge survive a CRUD on a different file.
        if self._entry_is_active(entry):
            current = self._find_entry_by_path(updated.path) or updated
            self._set_active_look(current)
        self.status(tr("Updated look {name}", name=updated.name))

    def _rename_look_entry(self, entry: LookEntry) -> None:
        """Ask for a new name and rename the user look and its file."""
        name, accepted = QInputDialog.getText(
            self, tr("Rename look"), tr("Look name"), text=entry.name,
        )
        if not accepted:
            return
        try:
            renamed = rename_user_look(entry, name)
        except (OSError, ValueError, PermissionError) as exc:
            self.report(tr("Cannot rename look: {error}", error=str(exc)))
            return
        was_active = self._entry_is_active(entry)
        self._reload_looks_catalogue()
        if was_active:
            self._set_active_look(self._find_entry_by_path(renamed.path) or renamed)
        self.status(tr("Renamed look {name}", name=renamed.name))

    def _duplicate_look_entry(self, entry: LookEntry) -> None:
        """Copy one look into Mine, curated entries included."""
        try:
            if entry.readonly:
                payload = json.loads(entry.path.read_text(encoding="utf-8"))
                copy = save_user_look(
                    f"{entry.name} Copy", payload, directory=user_looks_dir(),
                )
            else:
                copy = duplicate_user_look(entry, directory=user_looks_dir())
        except (OSError, ValueError, PermissionError) as exc:
            self.report(tr("Cannot duplicate look: {error}", error=str(exc)))
            return
        was_active = self._entry_is_active(entry)
        self._reload_looks_catalogue()
        if was_active:
            self._set_active_look(self._find_entry_by_path(entry.path) or entry)
        self.status(tr("Duplicated look {name}", name=copy.name))

    def _delete_look_entry(self, entry: LookEntry) -> None:
        """Ask for confirmation, delete one user look and refresh the drawer."""
        answer = QMessageBox.question(
            self, tr("Delete look"),
            tr("Delete the look {name}? This cannot be undone.", name=entry.name),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            delete_user_look(entry)
        except (OSError, ValueError, PermissionError) as exc:
            self.report(tr("Cannot delete look: {error}", error=str(exc)))
            return
        was_active = self._entry_is_active(entry)
        self._reload_looks_catalogue()
        if was_active:
            self._set_active_look(None)
        self.status(tr("Deleted look {name}", name=entry.name))

    def load_preset_dialog(self) -> None:
        """Ask for a preset file and load it."""
        path = self._ask_path(tr("Load preset"), "preset_dir", "", PRESET_FILTER, save=False)
        if path is not None:
            self._load_preset_path(Path(path))

    def _read_preset(
        self, path: Path,
    ) -> tuple[str, PipelineSpec, EffectStack, dict, dict[int, int]]:
        """Read a preset into a mode, a spec, a stack, its masks and its pinned streams.

        Every effect the file names is resolved here, inside the caller's ``try``: an
        unknown one raises a ValueError with its name, so loading fails before the
        document is touched instead of leaving a half-applied preset behind.
        """
        text = path.read_text(encoding="utf-8")
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid preset JSON: {exc}") from exc
        version = int(raw.get("version", 1)) if isinstance(raw, dict) else 1
        locked: dict[int, int] = {}
        if version >= 3:
            app = raw.get("app") if isinstance(raw, dict) else None
            preset = load_v3_preset(path, app=app if app in MODES else None)
            spec = to_pipeline_spec(preset)
            stack = EffectStack.from_entries(preset.effects)
            locked = _preset_locked_streams(preset)
            try:
                planes = glitch_presets.masks_of(preset)
            except (OSError, ValueError):
                planes = {}
        else:
            spec = load_legacy_preset(path)
            stack = _stack_from_spec(spec)
            planes = {}
        _validate_effects(spec)
        known = set(planes)
        stack = EffectStack([
            EffectSlot(slot.instance, slot.mask_id if slot.mask_id in known else None)
            for slot in stack.slots()
        ])
        mode = _mode_for_spec(spec)
        if mode == "glyph" and spec.renderer not in GLYPH_RENDERERS:
            spec.renderer = GLYPH_DEFAULT_RENDERER
            spec.renderer_style = dict(defaults_for(spec.renderer))
        return mode, spec, stack, planes, locked

    def _load_preset_path(self, path: Path) -> bool:
        """Adopt one preset: its mode, spec, stack, seed and masks, without touching the source."""
        try:
            mode, spec, stack, planes, locked = self._read_preset(path)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self.report(tr("Cannot load preset {name}: {error}", name=path.name, error=str(exc)))
            return False
        self._restoring_state = True
        try:
            # Remember the look of the mode the user is leaving BEFORE adopting the
            # preset, so switching back keeps their own Dither/Glyph settings.
            self._remember_look(self._mode)
            self._mode = mode
            self.spec = spec
            self.effect_stack = stack
            self.controller = _seed_controller(spec.seed, locked)
            self._set_mask_planes(planes)
            self._remember_look(mode)
            self._apply_mode_ui(mode)
            self._sync_all()
        finally:
            self._restoring_state = False
        self._update_source_ui()
        self._record_state()
        self.indicator.set_preset(path.name)
        self.indicator.set_image_loaded(self.prepared_source is not None)
        self._resolve_active_look(path)
        self.status(tr("Loaded preset {name}", name=path.name))
        return True

    def save_preset_dialog(self) -> None:
        """Ask for a path and write the current document as a v3 preset."""
        directory = _dither_user_preset_dir()
        directory.mkdir(parents=True, exist_ok=True)
        path = self._ask_path(
            tr("Save preset"), "preset_dir", str(directory / "look.json"), PRESET_FILTER,
            save=True,
        )
        if path is None:
            return
        try:
            preset = self._current_preset()
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text(preset_to_json(preset), encoding="utf-8")
        except (OSError, ValueError) as exc:
            self.report(tr("Cannot save preset {name}: {error}", name=Path(path).name,
                           error=str(exc)))
            return
        self.indicator.set_preset(Path(path).name)
        self.status(tr("Saved preset {name}", name=Path(path).name))

    # --- export and bridge ---------------------------------------------------------

    def export_dialog(self) -> list[Path]:
        """Open the shared full-resolution export dialog on the unified pipeline."""
        if self.prepared_source is None:
            self.report(tr("Load an image before exporting."))
            return []
        written = run_export_dialog(
            self.prepared_source,
            copy.deepcopy(self.spec),
            self,
            render_full=self._render_spec_full,
            settings=self._settings,
            tr=tr,
        )
        if written:
            self.status(tr("Exported {name}", name=written[0].name))
        return written

    def export_text(self) -> None:
        """Ask for a text path and write the txt, ansi or html layout of the current spec."""
        prepared = self.prepared_source if self.prepared_source is not None else self.source
        if prepared is None:
            self.report(tr("Load an image before exporting."))
            return
        path = self._ask_path(
            tr("Export text…"), "export_dir", "glyph.txt", TEXT_FILTER, save=True
        )
        if path is None:
            return
        try:
            result = write_render(
                prepared, copy.deepcopy(self.spec), Path(path), format_of(path)
            )
        except Exception as exc:  # noqa: BLE001 - report export failures cleanly
            self.report(str(exc))
            return
        for warning in result.warnings:
            self.status(warning)
        self.status(tr("Exported {name}", name=Path(result.path).name))

    def get_from_host(self) -> None:
        """Read the active PhotoCraft document into the studio."""
        self.get_requested.emit()

    def send_to_host(self) -> None:
        """Render and place the current document as a new PhotoCraft layer."""
        if self.prepared_source is None:
            self.report(tr("Load an image before sending."))
            return
        self._sync_spec_stack()
        self.context_changed.emit(self.render_context())
        self.status(tr("Rendering for PhotoCraft…"))
        self.send_requested.emit(copy.deepcopy(self.spec))

    # --- view, geometry and lifecycle ----------------------------------------------

    def _on_mode(self, mode: str) -> None:
        """Switch the preview canvas between before, after and split."""
        self.canvas.set_mode(mode)

    def _sync_mode_actions(self, mode: str) -> None:
        """Keep the Before/After/Split actions aligned with the canvas mode."""
        action = self.actions.get(f"mode_{mode}")
        if action is not None and not action.isChecked():
            action.setChecked(True)

    def toggle_split(self) -> None:
        """Toggle the draggable split curtain on the preview canvas."""
        self.canvas.toggle_split_mode()

    def _on_snapshots_toggled(self, checked: bool = False) -> None:
        """Show or hide the session snapshots dock."""
        self.snapshots_dock.setVisible(bool(checked))

    def set_fullscreen(self, on: bool) -> None:
        """Enter or leave fullscreen, keeping the check state in step with reality."""
        if on == self.isFullScreen():
            return
        self.showFullScreen() if on else self.showNormal()
        self.fullscreen_action.setChecked(on)
        self.leave_fullscreen.setEnabled(on)

    def toggle_fullscreen(self) -> None:
        """Flip between fullscreen and normal."""
        self.set_fullscreen(not self.isFullScreen())

    def available_area(self):
        """Return the screen area this window may use, margins excluded."""
        screen = self.screen() or QApplication.primaryScreen()
        return screen.availableGeometry()

    def _restore_window(self) -> None:
        """Open at the screen size, or at the saved size when this screen can hold it."""
        area = self.available_area()
        stored = self._settings.value(GEOMETRY_KEY)
        if isinstance(stored, QByteArray) and not stored.isEmpty():
            self.restoreGeometry(stored)
            self.setGeometry(clamp_to_area(self.geometry(), area))
        else:
            self.resize(area.size())
        if self._settings.value(FULLSCREEN_KEY, False, type=bool):
            self.set_fullscreen(True)

    def _remember_window(self) -> None:
        """Persist the geometry and the fullscreen state."""
        self._settings.setValue(GEOMETRY_KEY, self.saveGeometry())
        self._settings.setValue(FULLSCREEN_KEY, self.isFullScreen())
        self._settings.setValue(MODE_KEY, self._mode)

    # --- drag and drop and dialogs -------------------------------------------------

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802 (Qt signature)
        """Accept a drag carrying at least one local image file."""
        if dropped_images(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802 (Qt signature)
        """Open the first image of a drop, or report that the drop was ignored."""
        images = dropped_images(event.mimeData())
        if not images:
            self.status(tr("Ignored: no image in the drop"))
            event.ignore()
            return
        event.acceptProposedAction()
        self.open_path(images[0])

    def _ask_path(self, title: str, key: str, name: str, filters: str, *,
                  save: bool) -> str | None:
        """Ask for a path, remember its directory and return it, or None."""
        base = self._dialog_dir(key)
        dialog = QFileDialog.getSaveFileName if save else QFileDialog.getOpenFileName
        path, _ = dialog(self, title, str(Path(base) / name) if name else str(base), filters)
        if path:
            self._settings.setValue(key, str(Path(path).parent))
        return path or None

    def _dialog_dir(self, key: str) -> Path:
        """Return the directory a file dialog opens in."""
        stored = self._settings.value(key)
        return Path(str(stored)) if stored else Path.home()

    # --- messages ------------------------------------------------------------------

    def status(self, message: str) -> None:
        """Show one transient message in the bottom bar."""
        self.statusBar().showMessage(message, STATUS_MS)

    def report(self, message: str) -> None:
        """Show a failure in the status bar and a dialog, never a traceback."""
        LOGGER.info("reported: %s", message)
        self.status(message)
        QMessageBox.critical(self, APP_NAME, message)


def _glyph_user_preset_dir() -> Path:
    """Return Glyph's user preset directory without importing the whole window."""
    from lattice.modes.glyph.presets import user_preset_dir

    return user_preset_dir()


def _dither_user_preset_dir() -> Path:
    """Return Dither's user preset directory."""
    from lattice.presets import user_preset_dir

    return user_preset_dir()


def main(argv: list[str] | None = None) -> int:
    """Start the unified studio window and return the Qt exit code."""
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
