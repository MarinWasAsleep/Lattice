"""Main window: preview canvas, inspector, bottom bar and render worker."""

from __future__ import annotations

import copy
import logging
import warnings
from collections.abc import Callable, Sequence
from pathlib import Path

import numpy as np
from PySide6.QtCore import QSettings, Qt, QThread, Signal, SignalInstance
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QCloseEvent,
    QDragEnterEvent,
    QDropEvent,
    QKeySequence,
)
from PySide6.QtWidgets import (
    QApplication,
    QDockWidget,
    QFileDialog,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QTabWidget,
    QWidget,
)

import lattice.dither  # noqa: F401  (importing the package registers every algorithm)
import lattice.effects  # noqa: F401  (importing the package registers every effect)
import lattice.renderers  # noqa: F401  (importing the package registers every renderer)
from lattice import color
from lattice.bridge.photocraft import TESTED_PHOTOCRAFT_VERSION
from lattice.i18n import tr
from lattice.modes.dither.preprocess import descreen, detect_grid, snap_to_grid
from lattice.modes.dither.ui.algorithm_panel import AlgorithmPanel
from lattice.modes.dither.ui.commands import CommandController
from lattice.modes.dither.ui.effects_panel import EffectsPanel
from lattice.modes.dither.ui.palette_panel import PalettePanel
from lattice.modes.dither.ui.preset_browser import PresetController
from lattice.palettes.builtin import builtin_names
from lattice.pipeline import PaletteSpec, PipelineSpec, render
from lattice.presets import is_within, shipped_preset_dir, user_preset_dir
from lattice.registry import list_algorithms
from lattice.types import RGB8, Image
from lattice.ui.canvas import PreviewCanvas
from lattice.ui.inspector import (
    INSPECTOR_WIDTH,
    BottomBar,
    Inspector,
    IntSlider,
    StepCombo,
    SwatchStrip,
    dock_inspector,
    labelled,
    linear,
    midtones,
    mirror,
    palette_colors,
    switch_for,
)
from lattice.ui.mutate import mutate_dither, randomize_dither
from lattice.ui.renderer_panel import RendererPanel
from lattice.ui.scrolling import page_of
from lattice.ui.snapshots import SnapshotItem, SnapshotPanel
from lattice.ui.worker import (
    MAX_SOURCE_SIDE,
    PreviewResult,
    RenderResult,
    RenderWorker,
    oversize_message,
)

LOGGER = logging.getLogger(__name__)

PANEL_TABS: tuple[str, ...] = ("Algorithm", "Palette", "Effects", "Renderer")
# Styles by what the dots look like, not by how they are computed.
DITHER_STYLES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Grain", ()),  # every error diffusion not named below
    ("Organic", ("blue_noise", "ostromoukhov", "direct_binary_search", "riemersma",
                 "dot_diffusion", "random")),
    ("Pattern", ("bayer_2", "bayer_4", "bayer_8", "bayer_16", "yliluoma1", "yliluoma2",
                 "custom_ordered")),
    ("Print dots", ("halftone_dots", "halftone_squares", "cluster_dot_4", "cluster_dot_8")),
    ("Lines", ("lines_diagonal", "lines_horizontal", "lines_vertical", "halftone_lines")),
    ("Raw", ("threshold",)),
)
FAMILY_STYLES = {"error_diffusion": "Grain", "ordered": "Pattern", "halftone": "Print dots"}
TONE = linear(-1.0, 1.0)
SETTINGS_NAME = "LatticeDither"
GEOMETRY_KEY = "geometry"
PRESET_DIR = shipped_preset_dir()
IMAGE_FILTER = "Images (*.png *.jpg *.jpeg *.bmp *.tif *.tiff *.webp);;All files (*)"
PNG_FILTER = "PNG images (*.png);;All files (*)"
STATUS_MS = 5000
WORKER_STOP_MS = 5000
# §23: below this confidence the pre-pass must leave the image untouched.
MIN_GRID_CONFIDENCE = 0.5
GRID_FOUND = "Grid: {cell_w}×{cell_h} px, confidence {confidence:.2f}"
GRID_MISSING = "No grid found (confidence {confidence:.2f}); the source is left untouched"
UNTESTED_WARNING = (
    "PhotoCraft {version} not tested with Lattice Dither (tested: {tested}). "
    "Run tools/smoke_photocraft.py."
)


def _disconnect(signal: SignalInstance, slot: object) -> None:
    """Disconnect one slot from a signal, ignoring a connection that is already gone."""
    with warnings.catch_warnings():
        # PySide reports a missing connection as a RuntimeWarning, not an exception.
        warnings.simplefilter("ignore", RuntimeWarning)
        try:
            signal.disconnect(slot)
        except (RuntimeError, TypeError):
            LOGGER.debug("a signal was already disconnected")


class MainWindow(QMainWindow):
    """Application window owning the pipeline spec and the render worker."""

    preview_requested = Signal(object)
    export_requested = Signal(object)
    send_requested = Signal(object)
    get_requested = Signal()
    source_changed = Signal(object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("Lattice Dither"))
        self.resize(1280, 800)
        self.spec = PipelineSpec()
        self.source: Image | None = None
        self.prepared_source: Image | None = None
        self.worker: RenderWorker | None = None
        self.thread: QThread | None = None
        self._settings = QSettings(SETTINGS_NAME, SETTINGS_NAME)
        self._applied_job = -1
        self._export_path: Path | None = None
        self._version_warned = False
        self._last_image: RGB8 | None = None
        self._mutate_rng = np.random.default_rng()
        self.send_to_menu: QMenu | None = None
        self.canvas = PreviewCanvas(self)
        self.canvas.setAcceptDrops(False)
        self.canvas.viewport().setAcceptDrops(False)
        self.canvas.mode_changed.connect(self._sync_mode_actions)
        self.setCentralWidget(self.canvas)
        self.actions: dict[str, QAction] = {}
        self._build_actions()
        self.commands = CommandController(self)
        self._build_menus()
        self._build_dock()
        self._build_snapshots_dock()
        self._build_status_bar()
        geometry = self._settings.value(GEOMETRY_KEY)
        if geometry:
            self.restoreGeometry(geometry)
        # Set after the restored geometry, which may carry dock widths from an older layout.
        self.resizeDocks([self.dock], [INSPECTOR_WIDTH], Qt.Orientation.Horizontal)
        self._start_worker()
        self._load_spec(self.spec)

    def _add_action(
        self, key: str, text: str, slot: Callable[..., None], shortcut: QKeySequence | None = None
    ) -> QAction:
        """Create one action, register it under key and connect it to slot."""
        action = QAction(text, self)
        action.setObjectName(key)
        if shortcut is not None:
            action.setShortcut(shortcut)
        action.triggered.connect(slot)
        self.actions[key] = action
        self.addAction(action)
        return action

    def _build_actions(self) -> None:
        """Create every action of the contract and connect its slot."""
        std = QKeySequence.StandardKey
        self._add_action("open_image", tr("Open image"), self._on_open_image, std.Open)
        self._add_action(
            "get_from_photocraft", tr("Get from PhotoCraft"), self._on_get_from_photocraft
        )
        self._add_action(
            "send_to_photocraft", tr("Send to PhotoCraft"), self._on_send_to_photocraft
        )
        self._add_action("export_png", tr("Export PNG"), self._on_export_png, std.Save)
        self.mode_group = QActionGroup(self)
        for key, text, mode in (
            ("mode_before", "Before", "before"),
            ("mode_after", "After", "after"),
            ("mode_split", "Split", "split"),
        ):
            action = self._add_action(key, tr(text), lambda _c=False, m=mode: self._on_mode(m))
            action.setCheckable(True)
            action.setChecked(mode == "after")
            self.mode_group.addAction(action)
        self._add_action("zoom_fit", tr("Zoom Fit"), self.canvas.zoom_fit)
        self._add_action("zoom_100", tr("100 %"), lambda: self.canvas.set_zoom(1.0))
        self._add_action("zoom_200", tr("200 %"), lambda: self.canvas.set_zoom(2.0))
        self._add_action("zoom_400", tr("400 %"), lambda: self.canvas.set_zoom(4.0))
        for key, text in (("prepare_source", "Prepare source"), ("descreen", "Descreen")):
            action = self._add_action(key, tr(text), self._on_prepare_toggled)
            action.setCheckable(True)
            action.setChecked(False)
        toggle_split = self._add_action(
            "toggle_split", tr("Toggle split"), self._on_toggle_split, QKeySequence("Shift+Space")
        )
        toggle_split.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        mutate_action = self._add_action(
            "mutate",
            tr("Mutate"),
            lambda _checked=False: self.mutate(),
            QKeySequence("Ctrl+M"),
        )
        mutate_action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        randomize_action = self._add_action(
            "randomize",
            tr("Randomize"),
            lambda _checked=False: self.randomize(),
            QKeySequence("Ctrl+Shift+M"),
        )
        randomize_action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        snap_action = self._add_action("snapshots", tr("Snapshots"), self._on_snapshots_toggled)
        snap_action.setCheckable(True)
        snap_action.setChecked(False)
        self.presets = PresetController(self)

    def _build_menus(self) -> None:
        """Complete File and Edit, and add View: every action sits in a menu."""
        file_menu = self.commands.file_menu
        file_menu.addAction(self.actions["get_from_photocraft"])
        file_menu.addSeparator()
        for key in ("load_preset", "save_preset", "preset_prev", "preset_next"):
            file_menu.addAction(self.actions[key])
        edit_menu = self.commands.edit_menu
        edit_menu.addSeparator()
        edit_menu.addAction(self.actions["randomize"])
        edit_menu.addAction(self.actions["mutate"])
        self.view_menu = self.menuBar().addMenu(tr("View"))
        for keys in (("mode_before", "mode_after", "mode_split", "toggle_split"),
                     ("zoom_fit", "zoom_100", "zoom_200", "zoom_400"),
                     ("snapshots",)):
            for key in keys:
                self.view_menu.addAction(self.actions[key])
            self.view_menu.addSeparator()
        self.view_menu.addAction(self.actions["toggle_before_after"])
        self.view_menu.addAction(self.actions["rerender"])

    def _build_dock(self) -> None:
        """Create the inspector: Open and Export, Style, Palette, Adjust, then Advanced."""
        self.tabs = QTabWidget(self)
        self.tabs.setObjectName("panel_tabs")
        self.placeholder_tabs: dict[str, QLabel] = {}
        self.algorithm_panel = AlgorithmPanel(self.tabs)
        self.palette_panel = PalettePanel(self.tabs)
        self.effects_panel = EffectsPanel(self.tabs)
        # The shared renderer panel (D5) has its own four-method API (current(),
        # style_options(), set_renderer(), renderers()) instead of load_from/apply_to, so it
        # is added to the column but kept out of the spec-panel loop below.
        self.renderer_panel = RendererPanel(self.tabs)
        self._spec_panels: tuple[QWidget, ...] = (
            self.algorithm_panel,
            self.palette_panel,
            self.effects_panel,
        )
        panels = (*self._spec_panels, self.renderer_panel)
        self.panels: dict[str, QWidget] = dict(zip(PANEL_TABS, panels, strict=True))
        for name, panel in self.panels.items():
            self.tabs.addTab(panel, tr(name))
            panel.changed.connect(self.commands.on_panels_changed)
            panel.changed.connect(self._sync_simple)
        self.inspector = Inspector(self)
        self.inspector.add_header(self.actions["open_image"], self.actions["export_dialog"],
                                  self._settings)
        self._build_simple_controls()
        advanced = self.inspector.add_section("advanced", tr("Advanced"), collapsible=True,
                                              collapsed=True)
        for key in ("prepare_source", "descreen"):
            advanced.add(switch_for(self.actions[key], self.inspector.page, "dither"))
        advanced.add(self.tabs)
        self.dock = dock_inspector(self, self.inspector)

    def _build_simple_controls(self) -> None:
        """Build the few controls that change the picture the most, over the panels."""
        page = self.inspector.page
        self._styles: dict[str, list[tuple[str, str]]] = {name: [] for name, _ in DITHER_STYLES}
        self._style_of: dict[str, str] = {}
        named = {aid: name for name, ids in DITHER_STYLES for aid in ids}
        for info in list_algorithms():
            style = named.get(info.id) or FAMILY_STYLES.get(info.family, "Organic")
            self._styles[style].append((tr(info.name), info.id))
            self._style_of[info.id] = style
        style = self.inspector.add_section("style", tr("Style"))
        self.style_combo = StepCombo(page)
        self.style_combo.setObjectName("style_combo")
        self.style_combo.set_items((tr(name), name) for name, _ in DITHER_STYLES)
        self.algo_combo = StepCombo(page)
        self.algo_combo.setObjectName("algorithm_choice")
        style.add(self.style_combo)
        style.add(labelled(tr("Algorithm"), self.algo_combo, page))
        palette = self.inspector.add_section("palette", tr("Palette"))
        self.palette_combo = StepCombo(page)
        self.palette_combo.setObjectName("palette_combo")
        self.palette_combo.set_items((name, name) for name in builtin_names())
        self.swatches = SwatchStrip(page)
        palette.add(self.palette_combo)
        palette.add(self.swatches)
        adjust = self.inspector.add_section("adjust", tr("Adjust"))
        reset = adjust.add_trailing(QPushButton(tr("Reset"), page))
        reset.setObjectName("adjust_reset")
        reset.clicked.connect(self._reset_adjust)
        panel = self.algorithm_panel
        low, high = panel.pixel_size_spin.minimum(), panel.pixel_size_spin.maximum()
        self.sliders = {
            "pixel_size": IntSlider(tr("Scale"), low, high, 1, page),
            "brightness": IntSlider(tr("Brightness"), -100, 100, 0, page),
            "contrast": IntSlider(tr("Contrast"), -100, 100, 0, page),
            "gamma": IntSlider(tr("Midtones"), -100, 100, 0, page),
            "saturation": IntSlider(tr("Saturation"), -100, 100, 0, page),
        }
        mirror(self.sliders["pixel_size"], panel.pixel_size_spin, (int, int))
        mirror(self.sliders["brightness"], panel.brightness.spin, TONE)
        mirror(self.sliders["contrast"], panel.contrast.spin, TONE)
        mirror(self.sliders["gamma"], panel.gamma.spin, midtones())
        mirror(self.sliders["saturation"], panel.saturation.spin, TONE)
        for key, slider in self.sliders.items():
            slider.setObjectName(f"simple_{key}")
            adjust.add(slider)
        self.style_combo.activated.connect(self._on_style_chosen)
        self.algo_combo.activated.connect(
            lambda _i: self._select_algorithm(str(self.algo_combo.current_data())))
        self.palette_combo.activated.connect(self._on_palette_chosen)

    def _on_style_chosen(self, _index: int) -> None:
        """Offer the chosen style's algorithms and switch to its first one."""
        entries = self._styles.get(str(self.style_combo.current_data()), [])
        self.algo_combo.set_items(entries)
        if entries:
            self._select_algorithm(entries[0][1])

    def _on_palette_chosen(self, _index: int) -> None:
        """Switch the palette to the chosen built-in one, through the palette panel."""
        panel = self.palette_panel
        name = str(self.palette_combo.current_data())
        if panel.source() != "builtin":
            panel.source_buttons["builtin"].setChecked(True)
        panel.builtin_combo.setCurrentIndex(max(0, panel.builtin_combo.findText(name)))

    def _reset_adjust(self) -> None:
        """Put brightness, contrast, midtones and saturation back to neutral."""
        panel = self.algorithm_panel
        for row, value in ((panel.brightness, 0.0), (panel.contrast, 0.0), (panel.gamma, 1.0),
                           (panel.saturation, 0.0)):
            row.spin.setValue(value)

    def _sync_simple(self) -> None:
        """Show the panels' state in Style and Palette without announcing anything."""
        algorithm = self.algorithm_panel.algorithm_combo.currentData()
        style = self._style_of.get(str(algorithm))
        self.style_combo.select_data(style)
        self.algo_combo.set_items(self._styles.get(str(style), []))
        self.algo_combo.select_data(algorithm)
        panel = self.palette_panel
        name = str(panel.builtin_combo.currentText())
        self.palette_combo.select_data(name)
        if panel.source() == "builtin":
            self.swatches.set_colors(palette_colors(PaletteSpec(source="builtin", name=name)))
        else:
            self.swatches.set_colors(panel.colors())

    def _build_snapshots_dock(self) -> None:
        """Create the collapsible in-memory session snapshots dock (hidden by default)."""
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
        """Create the bottom bar with the render time, the grid, the preset and PhotoCraft."""
        bar = BottomBar(self.canvas, self.actions, self)
        self.setStatusBar(bar)
        self.bottom_bar = bar
        self.connection_label = QLabel(tr("PhotoCraft: unknown"), self)
        self.connection_label.setObjectName("connection_label")
        self.render_time_label = QLabel(tr("Render: -"), self)
        self.render_time_label.setObjectName("render_time_label")
        self.grid_label = QLabel(self)
        self.grid_label.setObjectName("grid_label")
        self.version_label = QLabel(self)
        self.version_label.setObjectName("version_warning")
        bar.add_left(self.render_time_label)
        for label in (self.grid_label, self.presets.label, self.connection_label,
                      self.version_label):
            bar.add_right(label)
        bar.showMessage(tr("Ready"))

    def _start_worker(self) -> None:
        """Create the render worker in its own thread and connect every signal."""
        self.thread = QThread(self)
        self.worker = RenderWorker(bridge=True, shortcut_name="PhotoCraft (Lattice Dither)")
        self.worker.moveToThread(self.thread)
        self.thread.started.connect(self.worker.start)
        self.thread.finished.connect(self.worker.deleteLater)
        self.preview_requested.connect(self.worker.request_preview)
        self.export_requested.connect(self.worker.request_export)
        self.send_requested.connect(self.worker.request_send)
        self.get_requested.connect(self.worker.request_get)
        self.source_changed.connect(self.worker.set_source)
        self.worker.preview_ready.connect(self._on_preview_ready)
        self.worker.export_ready.connect(self._on_export_ready)
        self.worker.image_ready.connect(self._set_source)
        self.worker.send_finished.connect(self._on_send_finished)
        self.worker.failed.connect(self._error)
        self.worker.progress.connect(self.statusBar().showMessage)
        self.worker.connection_state.connect(self.set_connection_state)
        self.worker.version_status_ready.connect(self._on_version_status)
        QApplication.instance().aboutToQuit.connect(self.shutdown)
        self.thread.start()

    def shutdown(self) -> None:
        """Stop the render worker; safe to call more than once."""
        if self.thread is not None:
            thread = self.thread
            if self.worker is not None:
                self.worker.stop_probing()
            thread.quit()
            if not thread.wait(WORKER_STOP_MS):
                LOGGER.warning("the render worker did not stop within %d ms", WORKER_STOP_MS)
                thread.wait()
            self.thread = self.worker = None
        self._release_hooks()

    def _release_hooks(self) -> None:
        """Detach the application-wide hooks this window installed.

        The preset controller is an application-wide event filter and ``aboutToQuit``
        keeps a reference to the window, so without this every closed window stays
        registered and every later event is filtered by one more dead controller. The
        window itself is deliberately left reachable: PySide never calls ``__del__`` on a
        widget, so a window that is collected without ``close()`` would take a running
        ``QThread`` with it and corrupt the heap.
        """
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self.presets)
            _disconnect(app.aboutToQuit, self.shutdown)

    def closeEvent(self, event: QCloseEvent) -> None:
        """Remember the window geometry and stop the worker thread."""
        self._settings.setValue(GEOMETRY_KEY, self.saveGeometry())
        self.shutdown()
        super().closeEvent(event)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        """Accept a drag that carries at least one image file."""
        self.commands.drag_enter(event)

    def dropEvent(self, event: QDropEvent) -> None:
        """Open the first image of a drop, ignoring anything else."""
        self.commands.drop(event)

    def panel_for(self, name: str) -> QWidget:
        """Return the panel of one settings tab, looking through its scroll area."""
        return page_of(self.tabs, self.tab_index(name))

    def tab_index(self, name: str) -> int:
        """Return the index of the panel tab called name, or -1."""
        wanted = tr(name)
        for index in range(self.tabs.count()):
            if self.tabs.tabText(index) == wanted:
                return index
        return -1

    def replace_tab(self, name: str, widget: QWidget) -> None:
        """Replace the tab called name with widget."""
        index = self.tab_index(name)
        if index < 0:
            raise KeyError(f"unknown tab {name!r}")
        old = self.tabs.widget(index)
        self.tabs.removeTab(index)
        self.tabs.insertTab(index, widget, tr(name))
        self.placeholder_tabs.pop(name, None)
        if old is not None:
            old.deleteLater()

    def set_connection_state(self, state: str) -> None:
        """Show the PhotoCraft connection state in the status bar."""
        self.connection_label.setText(tr("PhotoCraft: {state}", state=tr(state)))

    def set_render_time(self, seconds: float | None) -> None:
        """Show the last render time in the status bar."""
        if seconds is None:
            text = tr("Render: -")
        else:
            text = tr("Render: {ms} ms", ms=f"{seconds * 1000.0:.0f}")
        self.render_time_label.setText(text)

    def _load_spec(self, spec: PipelineSpec, *, record: bool = True) -> None:
        """Adopt spec as the current pipeline and show it in every panel."""
        self.spec = spec
        for panel in self._spec_panels:
            panel.load_from(spec)
        # The renderer pair is shown by the shared panel, which takes it through set_renderer:
        # the loaded name and its style, with the option fields rebuilt for that name.
        self.renderer_panel.set_renderer(spec.renderer, dict(spec.renderer_style))
        if record:
            self.commands.record(spec, coalesce=False)
        self._sync_simple()
        self._request_preview()

    def _rebuild_spec(self) -> None:
        """Write every panel field into the spec owned by the window."""
        for panel in self._spec_panels:
            panel.apply_to(self.spec)
        self.spec.renderer = self.renderer_panel.current()
        self.spec.renderer_style = self.renderer_panel.style_options()

    def _request_preview(self) -> None:
        """Hand a copy of the current spec to the worker for a debounced preview."""
        if self.source is None or self.worker is None:
            return
        self._rebuild_spec()
        self.preview_requested.emit(copy.deepcopy(self.spec))

    def _emit_full_render(self, signal: SignalInstance, message: str) -> None:
        """Rebuild the spec and hand a copy to the worker for a full-resolution render."""
        if self.source is None:
            self._error(tr("Load an image first."))
            return
        self._rebuild_spec()
        self.statusBar().showMessage(message)
        signal.emit(copy.deepcopy(self.spec))

    def _set_source(self, image: Image) -> None:
        """Adopt image as the pipeline source and refresh the preview."""
        self.source = np.ascontiguousarray(image, dtype=np.float32)
        self._refresh_source()

    def render_current_full(self) -> RGB8 | None:
        """Render the current pipeline at full resolution, or return None without a source."""
        source = self.prepared_source if self.prepared_source is not None else self.source
        if source is None:
            self.statusBar().showMessage(tr("Load an image before sending."), STATUS_MS)
            return None
        self._rebuild_spec()
        return render(source, copy.deepcopy(self.spec))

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
            self.statusBar().showMessage(tr("Invalid image format."), STATUS_MS)
            return False
        if oversize_message(array.shape) is not None:
            height, width = int(array.shape[0]), int(array.shape[1])
            self.statusBar().showMessage(
                tr(
                    "Image is {width}×{height} px, above the {limit} px limit.",
                    width=width,
                    height=height,
                    limit=MAX_SOURCE_SIDE,
                ),
                STATUS_MS,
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
        self._set_source(converted)
        if source_label:
            self.statusBar().showMessage(
                tr("Received from {source}", source=source_label), STATUS_MS
            )
        return True

    def set_transfer_targets(
        self,
        targets: Sequence[tuple[str, str]],
        handler: Callable[[str], object],
    ) -> None:
        """Fill File > Send to with the sibling modes."""
        self.commands.set_transfer_targets(targets, handler)
        self.send_to_menu = self.commands.transfer_menu

    def _refresh_source(self) -> None:
        """Recompute the prepared source and hand it to the palette panel and the worker."""
        prepared = self._prepare_source(self.source)
        self.prepared_source = prepared
        if prepared is not None:
            self.palette_panel.set_source_image(prepared)
        self.source_changed.emit(prepared)
        self._request_preview()

    def _prepare_source(self, image: Image | None) -> Image | None:
        """Run the optional §23 pre-pass, reporting the grid before it is applied."""
        if image is None:
            return None
        prepare = self.actions["prepare_source"].isChecked()
        screen = self.actions["descreen"].isChecked()
        if not prepare and not screen:
            self.grid_label.clear()
            return image
        cell_w, cell_h, offset_x, offset_y, confidence = detect_grid(image)
        self.grid_label.setText(self._grid_report(cell_w, cell_h, confidence))
        if confidence < MIN_GRID_CONFIDENCE:
            return image
        out = snap_to_grid(image, (cell_w, cell_h, offset_x, offset_y)) if prepare else image
        if screen:
            out = descreen(out)
        return np.ascontiguousarray(out, dtype=np.float32)

    def _grid_report(self, cell_w: int, cell_h: int, confidence: float) -> str:
        """Return the status text describing the detected lattice and its confidence."""
        if confidence < MIN_GRID_CONFIDENCE:
            return tr(GRID_MISSING, confidence=confidence)
        return tr(GRID_FOUND, cell_w=cell_w, cell_h=cell_h, confidence=confidence)

    def _on_prepare_toggled(self, _checked: bool = False) -> None:
        """Re-run the pre-pass on the current source after a toggle changed."""
        if self.source is not None:
            self._refresh_source()

    def _select_algorithm(self, algorithm_id: str) -> None:
        """Select one algorithm in the Algorithm panel, exactly as its combo would."""
        combo = self.algorithm_panel.algorithm_combo
        index = combo.findData(algorithm_id)
        if index < 0:
            LOGGER.warning("unknown algorithm %r", algorithm_id)
            return
        combo.setCurrentIndex(index)

    def _on_preview_ready(self, result: PreviewResult) -> None:
        """Show a finished preview, dropping results older than the last one shown."""
        if result.job < self._applied_job:
            return
        self._applied_job = result.job
        self._last_image = result.image
        self.canvas.set_original(result.original)
        self.canvas.set_image(result.image)
        self.set_render_time(result.seconds)

    def _on_export_ready(self, result: RenderResult) -> None:
        """Write a finished full-resolution render to the chosen PNG path."""
        path, self._export_path = self._export_path, None
        if path is None:
            return
        try:
            color.to_pil_auto(result.image).save(path, format="PNG")
        except OSError as exc:
            self._error(tr("Cannot write {path}: {error}", path=repr(str(path)), error=str(exc)))
            return
        self.statusBar().showMessage(tr("Exported {name}", name=path.name), STATUS_MS)

    def _on_send_finished(self, layer: int) -> None:
        """Report the layer created by Send to PhotoCraft."""
        message = tr("Sent to PhotoCraft as layer {layer}", layer=layer)
        self.statusBar().showMessage(message, STATUS_MS)

    def _on_version_status(self, status: str, installed: str | None) -> None:
        """Warn once per launch when the installed PhotoCraft version is untested."""
        if status != "untested" or self._version_warned:
            return
        self._version_warned = True
        version = installed or tr("unknown version")
        self.version_label.setText(
            tr(UNTESTED_WARNING, version=version, tested=TESTED_PHOTOCRAFT_VERSION)
        )

    def _on_open_image(self) -> None:
        """Ask for an image file and load it as the pipeline source."""
        path = self._ask_path(tr("Open image"), "image_dir", "", tr(IMAGE_FILTER), save=False)
        if path is not None:
            self.commands.open_path(path)

    def _on_get_from_photocraft(self) -> None:
        """Fetch the visible PhotoCraft document as the pipeline source."""
        self.get_requested.emit()

    def _on_send_to_photocraft(self) -> None:
        """Render at full resolution and place the result as a new PhotoCraft layer."""
        self._emit_full_render(self.send_requested, tr("Rendering for PhotoCraft…"))

    def _on_export_png(self) -> None:
        """Ask for a PNG path and export the full-resolution render there."""
        if self.source is None:
            self._error(tr("Load an image before exporting."))
            return
        path = self._ask_path(tr("Export PNG"), "export_dir", "", tr(PNG_FILTER), save=True)
        if path is None:
            return
        self._export_path = Path(path)
        self._emit_full_render(self.export_requested, tr("Rendering for export…"))

    def _preset_dirs(self) -> tuple[Path, ...]:
        """Return the preset search order: the shipped presets first, then the user ones."""
        return (PRESET_DIR, user_preset_dir())

    def _preset_dir(self) -> Path:
        """Return the directory presets are saved to: the user one, never the shipped one."""
        return user_preset_dir()

    def _on_mode(self, mode: str) -> None:
        """Switch the preview canvas to the given mode."""
        self.canvas.set_mode(mode)

    def _sync_mode_actions(self, mode: str) -> None:
        """Keep the Before/After/Split actions aligned with the canvas mode."""
        action = self.actions.get(f"mode_{mode}")
        if action is not None and not action.isChecked():
            action.setChecked(True)

    def _on_toggle_split(self) -> None:
        """Toggle the draggable split curtain on the preview canvas."""
        self.canvas.toggle_split_mode()

    def _on_snapshots_toggled(self, checked: bool = False) -> None:
        """Show or hide the session snapshots dock."""
        self.snapshots_dock.setVisible(bool(checked))

    def mutate(self, rng: np.random.Generator | int | None = None) -> PipelineSpec:
        """Apply a smart, undoable mutation to the current Dither pipeline."""
        self._rebuild_spec()
        gen = self._mutate_rng if rng is None else rng
        mutated = mutate_dither(self.spec, gen)
        self._load_spec(mutated, record=True)
        self.statusBar().showMessage(tr("Mutated pipeline"), STATUS_MS)
        return copy.deepcopy(self.spec)

    def randomize(self, rng: np.random.Generator | int | None = None) -> PipelineSpec:
        """Draw a whole new, undoable Dither pipeline at random."""
        self._rebuild_spec()
        gen = self._mutate_rng if rng is None else rng
        randomized = randomize_dither(self.spec, gen)
        self._load_spec(randomized, record=True)
        self.statusBar().showMessage(tr("Randomized pipeline"), STATUS_MS)
        return copy.deepcopy(self.spec)

    def take_snapshot(self, label: str | None = None) -> SnapshotItem:
        """Store the current pipeline spec and preview thumbnail in the session snapshots panel."""
        self._rebuild_spec()
        thumb = self.canvas.after_qimage()
        if thumb is None:
            thumb = self._last_image if self._last_image is not None else self.prepared_source
        item = self.snapshot_panel.add_snapshot(self.spec, thumb, label=label)
        self.statusBar().showMessage(tr("Saved {label}", label=item.label), STATUS_MS)
        return item

    def restore_snapshot(self, snapshot_id: int) -> bool:
        """Restore one stored snapshot onto the Dither pipeline (recorded on UndoStack)."""
        item = self.snapshot_panel.store.get(snapshot_id)
        if item is None:
            return False
        self._load_spec(item.spec, record=True)
        self.statusBar().showMessage(tr("Restored {label}", label=item.label), STATUS_MS)
        return True

    def _error(self, message: str) -> None:
        """Show a modal error box and mirror the message in the status bar."""
        LOGGER.warning("%s", message)
        self.statusBar().showMessage(message, STATUS_MS)
        QMessageBox.critical(self, tr("Lattice Dither"), message)

    def _ask_path(self, title: str, key: str, name: str, filters: str, *, save: bool) -> str | None:
        """Ask for a file path, remember its directory and return it, or None."""
        base = self._dialog_dir(key)
        dialog = QFileDialog.getSaveFileName if save else QFileDialog.getOpenFileName
        path, _ = dialog(self, title, str(Path(base) / name) if name else str(base), filters)
        if path:
            self._settings.setValue(key, str(Path(path).parent))
        return path or None

    def _dialog_dir(self, key: str) -> Path:
        """Return the directory a file dialog opens in, keeping presets out of the shipped tier."""
        stored = self._settings.value(key)
        if key == "preset_dir":
            if stored and not is_within(str(stored), PRESET_DIR):
                return Path(stored)
            user = self._preset_dir()
            return user if user.is_dir() else PRESET_DIR
        return Path(stored) if stored else Path.home()
