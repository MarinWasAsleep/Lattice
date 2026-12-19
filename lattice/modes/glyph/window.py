"""Main window of Lattice Glyph: selector, live preview, palette, presets and bridge.

The window owns the only ``PipelineSpec`` and hands every job to a controller:

- previews go to the shared ``RenderWorker`` on a helper thread;
- exports go to ``ExportController``, which calls the same functions the CLI calls, so the
  CLI and the GUI cannot produce different bytes for the same preset (G9);
- host work goes to ``BridgeController``, and an absent host is a status-bar message.

The shared widgets of ``lattice.ui`` are consumed, never reimplemented: canvas, worker,
export dialog, preset indicator, empty state, bridge dot and the glyph browser.
"""

from __future__ import annotations

import copy
import logging
from collections.abc import Callable, Sequence
from pathlib import Path

import numpy as np
from PySide6.QtCore import QSettings, Qt, QThread, Signal
from PySide6.QtGui import QAction, QCloseEvent, QDragEnterEvent, QDropEvent, QKeySequence
from PySide6.QtWidgets import (
    QDockWidget,
    QFileDialog,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QTabWidget,
    QWidget,
)

import lattice.dither  # noqa: F401  (registers every algorithm)
import lattice.effects  # noqa: F401  (registers every effect)
import lattice.renderers  # noqa: F401  (registers every renderer)
from lattice.i18n import tr
from lattice.modes.glyph import APP_NAME
from lattice.modes.glyph import presets as preset_tools
from lattice.modes.glyph.actions import build_actions, build_menus, dropped_images
from lattice.modes.glyph.bridge_actions import DEFAULT_HOST
from lattice.modes.glyph.bridge_controller import BridgeController
from lattice.modes.glyph.document import DocumentError, load_image
from lattice.modes.glyph.export_actions import ExportController
from lattice.modes.glyph.palette_panel import PalettePanel
from lattice.modes.glyph.preset_panel import PresetPanel
from lattice.palettes.builtin import builtin_names
from lattice.pipeline import MAX_PIXEL_SIZE, MIN_PIXEL_SIZE, PaletteSpec, PipelineSpec
from lattice.types import RGB8, Image
from lattice.ui import (
    BridgeStatusDot,
    EmptyState,
    PresetIndicator,
    PreviewCanvas,
    RendererPanel,
    RenderWorker,
    oversize_message,
    preview_proxy,
)
from lattice.ui.actions import attach_send_to
from lattice.ui.glyph_browser import GlyphBrowser
from lattice.ui.inspector import (
    BottomBar,
    Inspector,
    IntSlider,
    StepCombo,
    SwatchStrip,
    dock_inspector,
    labelled,
    linear,
    midtones,
    palette_colors,
)
from lattice.ui.mutate import mutate_glyph, randomize_glyph
from lattice.ui.snapshots import SnapshotItem, SnapshotPanel
from lattice.ui.undo import UndoStack

LOGGER = logging.getLogger(__name__)

SETTINGS_NAME = "LatticeGlyph"
GEOMETRY_KEY = "geometry"
IMAGE_FILTER = "Images (*.png *.jpg *.jpeg *.bmp *.tif *.tiff *.webp);;All files (*)"
PANEL_TABS = ("Renderer", "Palette", "Presets", "Ramps")
# Styles by what the image looks like; placed, stroke, plotter and pixel stay in Advanced.
GLYPH_STYLES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ASCII", ("glyph_ramp", "text", "glyph_shape")),
    ("Braille", ("braille",)),
    ("Blocks", ("quadrant", "half_block", "sextant")),
)
RENDERER_NAMES = {
    "glyph_ramp": "Ramp", "text": "Text", "glyph_shape": "Shape match", "braille": "Braille",
    "quadrant": "Quadrant", "half_block": "Half block", "sextant": "Sextant",
}
TONE = linear(-1.0, 1.0)
PERCENT = linear(0.0, 1.0, 0, 100)
STATUS_MS = 5000
STOP_MS = 5000
EMPTY_TEXT = "Open an image, or drop one here, to start rendering glyphs."
NO_SOURCE = "Load an image before rendering."


class MainWindow(QMainWindow):
    """Application window owning the pipeline spec, the render worker and the bridge."""

    preview_requested = Signal(object)
    source_changed = Signal(object)

    def __init__(self, parent: QWidget | None = None, *,
                 preset_dirs: tuple[Path, ...] | None = None) -> None:
        """Build the canvas, the docks, the status bar and the helper threads."""
        super().__init__(parent)
        self.setWindowTitle(APP_NAME)
        self.resize(1280, 800)
        self.spec: PipelineSpec = preset_tools.default_spec()
        self._restoring_state = False
        self._mutate_rng = np.random.default_rng()
        self.undo_stack: UndoStack[PipelineSpec] = UndoStack()
        self.source: Image | None = None
        self.source_path: Path | None = None
        self.worker: RenderWorker | None = None
        self.render_thread: QThread | None = None
        self._settings = QSettings(SETTINGS_NAME, SETTINGS_NAME)
        self.exporter = ExportController(self)
        self.bridge = BridgeController(self)
        self.canvas = PreviewCanvas(self)
        self.canvas.mode_changed.connect(self._sync_mode_actions)
        self.empty = EmptyState(EMPTY_TEXT)
        self.stack = QStackedWidget(self)
        self.stack.addWidget(self.empty)
        self.stack.addWidget(self.canvas)
        self.stack.setCurrentWidget(self.empty)
        self.setCentralWidget(self.stack)
        self.setAcceptDrops(True)
        self.action_map = build_actions(self)
        self._build_exploration_actions()
        build_menus(self, self.action_map)
        self.send_to_menu: QMenu | None = None
        self._build_dock(preset_dirs)
        self._build_snapshots_dock()
        self._build_status_bar()
        geometry = self._settings.value(GEOMETRY_KEY)
        if geometry:
            self.restoreGeometry(geometry)
        self._start_worker()
        self.bridge.pulled.connect(self._on_pulled)
        self.bridge.pushed.connect(self._on_pushed)
        self.bridge.failed.connect(self.report)
        self.bridge.absent.connect(self.status)
        self.bridge.progress.connect(self.status)
        self.apply_spec(preset_tools.default_spec(), announce=False, record=False)
        self.undo_stack.reset(self.spec)
        self._update_undo_actions()

    # --- construction ------------------------------------------------------------

    def _build_exploration_actions(self) -> None:
        """Create Undo, Redo, Split toggle, Mutate, Randomize and Snapshots."""
        undo_action = QAction(tr("Undo"), self)
        undo_action.setObjectName("undo")
        undo_action.setShortcuts([QKeySequence("Ctrl+Z")])
        undo_action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        undo_action.triggered.connect(self.undo)
        self.addAction(undo_action)
        self.action_map["undo"] = undo_action

        redo_action = QAction(tr("Redo"), self)
        redo_action.setObjectName("redo")
        redo_action.setShortcuts([QKeySequence("Ctrl+Shift+Z"), QKeySequence("Ctrl+Y")])
        redo_action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        redo_action.triggered.connect(self.redo)
        self.addAction(redo_action)
        self.action_map["redo"] = redo_action

        toggle_split = QAction(tr("Toggle split"), self)
        toggle_split.setObjectName("toggle_split")
        toggle_split.setShortcut(QKeySequence("Shift+Space"))
        toggle_split.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        toggle_split.triggered.connect(self.toggle_split)
        self.addAction(toggle_split)
        self.action_map["toggle_split"] = toggle_split

        mutate_action = QAction(tr("Mutate"), self)
        mutate_action.setObjectName("mutate")
        mutate_action.setShortcut(QKeySequence("Ctrl+M"))
        mutate_action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        mutate_action.triggered.connect(lambda _checked=False: self.mutate())
        self.addAction(mutate_action)
        self.action_map["mutate"] = mutate_action

        randomize_action = QAction(tr("Randomize"), self)
        randomize_action.setObjectName("randomize")
        randomize_action.setShortcut(QKeySequence("Ctrl+Shift+M"))
        randomize_action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        randomize_action.triggered.connect(lambda _checked=False: self.randomize())
        self.addAction(randomize_action)
        self.action_map["randomize"] = randomize_action

        snapshots_action = QAction(tr("Snapshots"), self)
        snapshots_action.setObjectName("snapshots")
        snapshots_action.setCheckable(True)
        snapshots_action.setChecked(False)
        snapshots_action.triggered.connect(self._on_snapshots_toggled)
        self.addAction(snapshots_action)
        self.action_map["snapshots"] = snapshots_action


    def _build_snapshots_dock(self) -> None:
        """Create the collapsible in-memory session snapshots dock (hidden by default)."""
        self.snapshot_panel = SnapshotPanel(self)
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
            lambda visible: self.action_map["snapshots"].setChecked(visible)
        )
        self.snapshot_panel.snapshot_requested.connect(self.take_snapshot)
        self.snapshot_panel.snapshot_selected.connect(self.restore_snapshot)

    def _build_dock(self, preset_dirs: tuple[Path, ...] | None) -> None:
        """Create the inspector: Open and Export, Style, Colour, Adjust, then Advanced."""
        self.tabs = QTabWidget(self)
        self.tabs.setObjectName("panel_tabs")
        self.renderer_panel = RendererPanel(self.tabs)
        self.palette_panel = PalettePanel(self.tabs)
        self.preset_panel = PresetPanel(preset_dirs, self.tabs)
        self.glyph_browser = GlyphBrowser(self.tabs)
        self.panels: dict[str, QWidget] = dict(zip(
            PANEL_TABS,
            (self.renderer_panel, self.palette_panel, self.preset_panel, self.glyph_browser),
            strict=True,
        ))
        for name, panel in self.panels.items():
            self.tabs.addTab(panel, tr(name))
        self.inspector = Inspector(self)
        self.inspector.add_header(self.action_map["open_image"], self.action_map["export_image"],
                                  self._settings)
        self._build_simple_controls()
        advanced = self.inspector.add_section("advanced", tr("Advanced"), collapsible=True,
                                              collapsed=True)
        advanced.add(self.tabs)
        self.dock = dock_inspector(self, self.inspector)
        self.renderer_panel.changed.connect(self.on_panels_changed)
        self.palette_panel.changed.connect(self.on_panels_changed)
        self.preset_panel.loaded.connect(self.load_spec)
        self.preset_panel.save_requested.connect(self.save_preset_to)
        self.preset_panel.failed.connect(self.report)
        self.glyph_browser.ramp_chosen.connect(self.on_ramp_chosen)

    def _build_simple_controls(self) -> None:
        """Build the few controls that change the picture the most."""
        page = self.inspector.page
        style = self.inspector.add_section("style", tr("Style"))
        self.style_combo = StepCombo(page)
        self.style_combo.setObjectName("style_combo")
        self.style_combo.set_items((tr(name), name) for name, _ids in GLYPH_STYLES)
        self.renderer_combo = StepCombo(page)
        self.renderer_combo.setObjectName("renderer_combo")
        style.add(self.style_combo)
        style.add(labelled(tr("Renderer"), self.renderer_combo, page))
        colour = self.inspector.add_section("colour", tr("Colour"))
        self.palette_combo = StepCombo(page)
        self.palette_combo.setObjectName("palette_combo")
        self.palette_combo.set_items((name, name) for name in builtin_names())
        self.swatches = SwatchStrip(page)
        colour.add(self.palette_combo)
        colour.add(self.swatches)
        adjust = self.inspector.add_section("adjust", tr("Adjust"))
        reset = adjust.add_trailing(QPushButton(tr("Reset"), page))
        reset.setObjectName("adjust_reset")
        reset.clicked.connect(self._reset_adjust)
        self.sliders = {
            "pixel_size": IntSlider(tr("Cell size"), MIN_PIXEL_SIZE, MAX_PIXEL_SIZE, 8, page),
            "brightness": IntSlider(tr("Brightness"), -100, 100, 0, page),
            "contrast": IntSlider(tr("Contrast"), -100, 100, 0, page),
            "gamma": IntSlider(tr("Midtones"), -100, 100, 0, page),
            "threshold": IntSlider(tr("Threshold"), 0, 100, 50, page),
        }
        for key, slider in self.sliders.items():
            slider.setObjectName(f"simple_{key}")
            adjust.add(slider)
            slider.changed.connect(lambda value, field=key: self._on_simple_slider(field, value))
        self.style_combo.activated.connect(self._on_style_chosen)
        self.renderer_combo.activated.connect(
            lambda _i: self._choose_renderer(str(self.renderer_combo.current_data())))
        self.palette_combo.activated.connect(self._on_palette_chosen)

    def _fill_renderers(self, style: object) -> None:
        """Offer the renderers of one style in the Renderer combo."""
        names = dict(GLYPH_STYLES).get(str(style), ())
        known = set(self.renderer_panel.renderers())
        self.renderer_combo.set_items(
            (tr(RENDERER_NAMES.get(name, name)), name) for name in names if name in known)

    def _on_style_chosen(self, _index: int) -> None:
        """Show the chosen style's renderers and switch to its first one."""
        style = self.style_combo.current_data()
        self._fill_renderers(style)
        names = dict(GLYPH_STYLES).get(str(style), ())
        if names and self.renderer_panel.current() not in names:
            self._choose_renderer(names[0])

    def _choose_renderer(self, name: str) -> None:
        """Select name in the renderer panel, which records and previews it as usual."""
        index = self.renderer_panel.selector.findData(name)
        if index >= 0:
            self.renderer_panel.selector.setCurrentIndex(index)

    def _on_palette_chosen(self, _index: int) -> None:
        """Switch to the chosen built-in palette."""
        palette = PaletteSpec(source="builtin", name=str(self.palette_combo.current_data()))
        self._restoring_state = True
        try:
            self.palette_panel.set_palette(palette)
        finally:
            self._restoring_state = False
        self.spec.palette = palette
        self.on_panels_changed()

    def _on_simple_slider(self, field: str, value: int) -> None:
        """Write one Adjust slider into the spec (or the threshold option) and render."""
        if self._restoring_state:
            return
        if field == "threshold":
            widget = self.renderer_panel.option_widget("threshold")
            if widget is not None:
                widget.setValue(PERCENT[1](value))
            return
        if field == "pixel_size":
            self.spec.pixel_size = int(value)
        elif field == "gamma":
            self.spec.gamma = midtones()[1](value)
        else:
            setattr(self.spec, field, TONE[1](value))
        self.on_panels_changed()

    def _reset_adjust(self) -> None:
        """Put brightness, contrast and midtones back to neutral."""
        self.spec.brightness = self.spec.contrast = 0.0
        self.spec.gamma = 1.0
        self.on_panels_changed()

    def _sync_simple(self) -> None:
        """Show the current spec in the simple controls, without announcing anything."""
        renderer = self.renderer_panel.current()
        style = next((name for name, ids in GLYPH_STYLES if renderer in ids), None)
        self.style_combo.select_data(style)
        self._fill_renderers(style)
        self.renderer_combo.select_data(renderer)
        palette = self.spec.palette
        builtin = palette is not None and palette.source == "builtin"
        self.palette_combo.select_data(palette.name if builtin else None)
        self.swatches.set_colors(palette_colors(palette))
        spec = self.spec
        self.sliders["pixel_size"].set_value(spec.pixel_size)
        self.sliders["brightness"].set_value(TONE[0](spec.brightness))
        self.sliders["contrast"].set_value(TONE[0](spec.contrast))
        self.sliders["gamma"].set_value(midtones()[0](spec.gamma))
        threshold = self.renderer_panel.option_widget("threshold")
        self.sliders["threshold"].setVisible(threshold is not None)
        if threshold is not None:
            self.sliders["threshold"].set_value(PERCENT[0](threshold.value()))

    def _build_status_bar(self) -> None:
        """Create the bottom bar with the render time, the bridge state and the preset."""
        bar = BottomBar(self.canvas, self.action_map, self)
        self.setStatusBar(bar)
        self.bottom_bar = bar
        self.bridge_dot = BridgeStatusDot(DEFAULT_HOST, self)
        self.connection_label = QLabel(f"{DEFAULT_HOST}: unknown", self)
        self.connection_label.setObjectName("connection_label")
        self.render_time_label = QLabel(tr("Render: -"), self)
        self.render_time_label.setObjectName("render_time_label")
        self.indicator = PresetIndicator(self)
        bar.add_left(self.render_time_label)
        for widget in (self.indicator, self.bridge_dot, self.connection_label):
            bar.add_right(widget)
        bar.showMessage(tr("Ready"))
        self.bridge_dot.state_changed.connect(self._on_state)

    def _start_worker(self) -> None:
        """Create the render worker in its own thread and connect its signals."""
        thread = QThread(self)
        worker = RenderWorker()
        worker.moveToThread(thread)
        thread.started.connect(worker.start)
        thread.finished.connect(worker.deleteLater)
        self.preview_requested.connect(worker.request_preview)
        self.source_changed.connect(worker.set_source)
        worker.preview_ready.connect(self._on_preview)
        worker.failed.connect(self.report)
        self.render_thread, self.worker = thread, worker
        thread.start()

    # --- lifecycle ---------------------------------------------------------------

    def shutdown(self) -> None:
        """Stop the helper threads and the bridge probe; safe to call more than once.

        The worker reference is released only once its thread has actually stopped: PySide
        deletes the C++ object with the last Python reference, and dropping it earlier frees
        a worker a running thread is still executing (a hard crash, not an exception).
        """
        self.bridge_dot.stop()
        self.bridge.stop()
        thread = self.render_thread
        if thread is None:
            return
        thread.quit()
        if not thread.wait(STOP_MS):
            LOGGER.warning("the render thread did not stop within %d ms", STOP_MS)
            thread.wait()
        self.render_thread = self.worker = None

    def closeEvent(self, event: QCloseEvent) -> None:
        """Remember the window geometry and stop the helper threads."""
        self._settings.setValue(GEOMETRY_KEY, self.saveGeometry())
        self.shutdown()
        super().closeEvent(event)

    # --- spec, panels and preview ------------------------------------------------

    def settings(self) -> QSettings:
        """Return the settings object the export dialog remembers its directory in."""
        return self._settings

    def spec_from_panels(self) -> PipelineSpec:
        """Return the spec the panels describe, keeping every field they do not show."""
        spec = copy.deepcopy(self.spec)
        spec.renderer = self.renderer_panel.current()
        spec.renderer_style = self.renderer_panel.style_options()
        if spec.palette is not None:  # a continuous spec keeps its null palette (§3)
            spec.palette = self.palette_panel.spec()
        return spec

    def _update_undo_actions(self) -> None:
        """Enable Undo and Redo actions only when history can step in that direction."""
        self.action_map["undo"].setEnabled(self.undo_stack.can_undo())
        self.action_map["redo"].setEnabled(self.undo_stack.can_redo())

    def _record_spec(self, spec: PipelineSpec, *, coalesce: bool = False) -> None:
        """Push spec onto UndoStack unless we are currently restoring history."""
        if self._restoring_state:
            return
        self.undo_stack.push(spec, coalesce=coalesce)
        self._update_undo_actions()

    def _should_coalesce(self, candidate: PipelineSpec) -> bool:
        """Coalesce only repeated tweaks on the same renderer and palette source."""
        prev = self.undo_stack.current()
        if prev is None:
            return False
        if prev.renderer != candidate.renderer:
            return False
        prev_src = None if prev.palette is None else prev.palette.source
        cur_src = None if candidate.palette is None else candidate.palette.source
        return prev_src == cur_src

    def undo(self) -> bool:
        """Step the Glyph pipeline back one undo entry."""
        spec = self.undo_stack.undo()
        if spec is None:
            self.status("Nothing to undo")
            self._update_undo_actions()
            return False
        self.apply_spec(spec, announce=True, record=False)
        self._update_undo_actions()
        return True

    def redo(self) -> bool:
        """Step the Glyph pipeline forward one redo entry."""
        spec = self.undo_stack.redo()
        if spec is None:
            self.status("Nothing to redo")
            self._update_undo_actions()
            return False
        self.apply_spec(spec, announce=True, record=False)
        self._update_undo_actions()
        return True

    def on_panels_changed(self) -> None:
        """Adopt the panels' spec, record undo history, mark modified and request a preview."""
        if self._restoring_state:
            return
        updated = self.spec_from_panels()
        self.spec = updated
        # Skip the transient custom palette with no colours: switching the source before
        # typing a single hex value is not a renderable state, and recording it would make
        # the first Undo land on an empty palette instead of the previous complete one.
        if updated.palette is not None and not self.palette_panel.valid_colours():
            self.indicator.pipeline_changed()
            self._request_preview()
            return
        self._record_spec(updated, coalesce=self._should_coalesce(updated))
        self.indicator.pipeline_changed()
        self._sync_simple()
        self._request_preview()

    def on_ramp_chosen(self, ramp_id: str) -> None:
        """Copy the ramp chosen in the glyph browser into the glyph_ramp option."""
        ramp = self.glyph_browser.catalogue().get(ramp_id).ramp
        style = dict(self.spec.renderer_style)
        style["ramp"] = ramp
        self._restoring_state = True
        try:
            self.renderer_panel.set_renderer("glyph_ramp", style)
        finally:
            self._restoring_state = False
        self.spec = self.spec_from_panels()
        self._record_spec(self.spec, coalesce=False)
        self.indicator.pipeline_changed()
        self.status(f"Ramp {ramp_id}")
        self._request_preview()

    def apply_spec(self, spec: PipelineSpec, announce: bool = True, *, record: bool = True) -> None:
        """Adopt spec, load the panels from it and request a preview."""
        self._restoring_state = True
        try:
            self.spec = spec
            self.renderer_panel.set_renderer(spec.renderer, dict(spec.renderer_style))
            if spec.palette is not None:
                self.palette_panel.set_palette(spec.palette)
        finally:
            self._restoring_state = False
        if record:
            self._record_spec(self.spec, coalesce=False)
        if announce:
            self.indicator.pipeline_changed()
        self._sync_simple()
        self._request_preview()

    def mutate(self, rng: np.random.Generator | int | None = None) -> PipelineSpec:
        """Apply a smart, undoable mutation to the current Glyph pipeline."""
        current = self.spec_from_panels()
        gen = self._mutate_rng if rng is None else rng
        mutated = mutate_glyph(current, gen)
        self.apply_spec(mutated, announce=True, record=True)
        self.status("Mutated pipeline")
        return copy.deepcopy(self.spec)

    def randomize(self, rng: np.random.Generator | int | None = None) -> PipelineSpec:
        """Draw a whole new, undoable Glyph pipeline at random."""
        current = self.spec_from_panels()
        gen = self._mutate_rng if rng is None else rng
        randomized = randomize_glyph(current, gen)
        self.apply_spec(randomized, announce=True, record=True)
        self.status("Randomized pipeline")
        return copy.deepcopy(self.spec)

    def take_snapshot(self, label: str | None = None) -> SnapshotItem:
        """Store the current Glyph spec and preview thumbnail in the session snapshots panel."""
        thumb = self.canvas.after_qimage()
        if thumb is None and self.source is not None:
            thumb = preview_proxy(self.source)
        item = self.snapshot_panel.add_snapshot(self.spec, thumb, label=label)
        self.status(f"Saved {item.label}")
        return item

    def restore_snapshot(self, snapshot_id: int) -> bool:
        """Restore one stored snapshot onto Glyph and push it onto UndoStack."""
        item = self.snapshot_panel.store.get(snapshot_id)
        if item is None:
            return False
        self.apply_spec(item.spec, announce=True, record=True)
        self.status(f"Restored {item.label}")
        return True

    def load_spec(self, spec: PipelineSpec) -> None:
        """Load a preset spec; the indicator names the preset as freshly applied."""
        self.apply_spec(spec, announce=False)
        path = self.preset_panel.selected_path()
        self.indicator.set_preset(None if path is None else path.name)
        self.indicator.set_image_loaded(self.source is not None)

    def _request_preview(self) -> None:
        """Ask the worker for a preview of the current spec, when an image is loaded."""
        if self.source is not None:
            self.preview_requested.emit(self.spec)

    def set_source(self, image: Image | None, path: Path | None = None) -> None:
        """Adopt image as the document source, refusing an oversized one honestly."""
        if image is not None:
            message = oversize_message(np.shape(image))
            if message is not None:
                self.report(message)
                return
            image = np.ascontiguousarray(image, dtype=np.float32)
        self.source = image
        self.source_path = path if image is not None else None
        self.bottom_bar.set_file(path.name if path is not None else "")
        self.canvas.set_original(None if image is None else preview_proxy(image))
        self.stack.setCurrentWidget(self.empty if image is None else self.canvas)
        self.indicator.set_image_loaded(image is not None)
        self.source_changed.emit(image)
        self._request_preview()

    def open_dialog(self) -> None:
        """Ask for an image file and open it."""
        path, _ = QFileDialog.getOpenFileName(self, "Open image", str(Path.home()), IMAGE_FILTER)
        if path:
            self.open_path(Path(path))

    def open_path(self, path: str | Path) -> bool:
        """Load path into the document; return True when it became the source."""
        try:
            image = load_image(Path(path))
        except DocumentError as exc:
            self.report(str(exc))
            return False
        self.set_source(image, Path(path))
        self.status(f"Opened {Path(path).name}")
        return True

    def _on_preview(self, result) -> None:
        """Show one finished preview and its duration."""
        self.canvas.set_original(result.original)
        self.canvas.set_image(result.image)
        self.stack.setCurrentWidget(self.canvas)
        self.render_time_label.setText(tr("Render: {ms} ms", ms=f"{result.seconds * 1000:.0f}"))

    def set_mode(self, mode: str) -> None:
        """Switch the preview canvas between before, after and split."""
        self.canvas.set_mode(mode)  # type: ignore[arg-type]
        self._sync_mode_actions(mode)

    def _sync_mode_actions(self, mode: str) -> None:
        """Keep the Before/After/Split actions aligned with canvas mode."""
        action = self.action_map.get(f"mode_{mode}")
        if action is not None and not action.isChecked():
            action.setChecked(True)

    def toggle_split(self) -> None:
        """Toggle the draggable split curtain on the preview canvas."""
        self.canvas.toggle_split_mode()

    def _on_snapshots_toggled(self, checked: bool = False) -> None:
        """Show or hide the session snapshots dock."""
        self.snapshots_dock.setVisible(bool(checked))

    # --- actions the menus and tests call by name -------------------------------

    def export_dialog(self) -> None:
        """Open the shared full-resolution export dialog."""
        self.exporter.dialog()

    def export_to(self, path: str | Path) -> dict:
        """Write the current render to path in the format the path names."""
        return self.exporter.to(path)

    def export_text(self) -> None:
        """Ask for a text-export path and write txt, ansi or html."""
        self.exporter.text()

    def save_preset_to(self, path: str | Path) -> None:
        """Write the current spec as a v3 preset and remember it as the applied one."""
        self.exporter.save_preset(str(path))

    def render_full(self, image: Image, spec: PipelineSpec):
        """Render spec on image through the function the CLI calls (G9)."""
        return self.exporter.render_full(image, spec)

    def render_current_full(self) -> RGB8 | None:
        """Render the current document at full resolution, or return None without a source."""
        if self.source is None:
            self.status("Load an image before sending.")
            return None
        spec = self.spec_from_panels()
        return self.render_full(self.source, spec)

    def receive_image(self, image: RGB8 | Image, *, source_label: str | None = None) -> bool:
        """Adopt an in-memory image (RGB8 or float32) non-destructively and refresh the preview.

        RGBA is accepted in its float32 straight-alpha form (the bridge returns that),
        exactly like the Studio window; a 4-channel uint8 buffer stays refused.
        """
        array = np.asarray(image)
        if (
            array.ndim != 3
            or array.shape[2] not in (3, 4)
            or array.shape[0] <= 0
            or array.shape[1] <= 0
            or (array.shape[2] == 4 and array.dtype == np.uint8)
        ):
            self.status("Invalid image format.")
            return False
        message = oversize_message(array.shape)
        if message is not None:
            self.status(message)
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
        self.set_source(converted, None)
        if source_label:
            self.status(f"Received from {source_label}")
        return True

    def set_transfer_targets(
        self,
        targets: Sequence[tuple[str, str]],
        handler: Callable[[str], object],
    ) -> None:
        """Fill File > Send to with the sibling modes."""
        attach_send_to(self, "glyph", targets, handler)

    # --- bridge ------------------------------------------------------------------

    def get_from_host(self) -> None:
        """Read the active document of the bridge host into this application."""
        self.bridge.pull()

    def send_to_host(self) -> None:
        """Place the current render in the bridge host; an absent host is a status line.

        The render runs on the bridge worker through the CLI's own function (G9), so a
        full-resolution send never freezes the window and a missing host is ``absent``:
        one status-bar message, never a modal dialog (§7, E9).
        """
        if self.source is None:
            self.report(NO_SOURCE)
            return
        self.bridge.push(self.source, self.spec)

    def _on_pulled(self, image: object, host: str) -> None:
        """Adopt a document pulled from a host, which has no source path."""
        if image is None:
            self.report(f"{host}: no document")
            return
        self.set_source(np.ascontiguousarray(np.asarray(image), dtype=np.float32))
        self.status(f"Read the {host} document")

    def _on_pushed(self, object_id: int) -> None:
        """Report a successful placement in the host."""
        self.status(f"Placed object {object_id}")

    def _on_state(self, state: str) -> None:
        """Show the host reachability in the status bar label."""
        self.connection_label.setText(f"{DEFAULT_HOST}: {state}")

    def check_bridge(self) -> None:
        """Ask the bridge status dot to probe the host now."""
        self.bridge_dot.check()

    # --- misc --------------------------------------------------------------------

    def status(self, message: str) -> None:
        """Show one transient message in the status bar."""
        self.statusBar().showMessage(message, STATUS_MS)

    def report(self, message: str) -> None:
        """Show a failure in the status bar and a dialog, never a traceback."""
        LOGGER.info("reported: %s", message)
        self.status(message)
        QMessageBox.critical(self, APP_NAME, message)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        """Accept a drag carrying at least one local image file."""
        if dropped_images(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:
        """Open the first image of a drop, or report that the drop was ignored."""
        images = dropped_images(event.mimeData())
        if not images:
            self.status("Ignored: no image in the drop")
            event.ignore()
            return
        event.acceptProposedAction()
        self.open_path(images[0])


__all__ = ["MainWindow", "PANEL_TABS"]
