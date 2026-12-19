"""Main window of Lattice Glitch: effect stack, live preview, seeds, masks, presets, bridge.

The window owns the spec, the stack, the mask planes and the SeedController. Previews go
to the GlitchWorker with an immutable context snapshot; exports call the CLI's own
render function (G9); an absent host is a status-bar message. Shared lattice.ui
widgets are consumed, never reimplemented.
"""

from __future__ import annotations

import copy
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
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
    QSizePolicy,
    QStackedWidget,
    QTabWidget,
    QToolButton,
    QWidget,
)

import lattice.effects  # noqa: F401  (registers every effect)
import lattice.renderers  # noqa: F401  (registers every renderer)
from lattice.i18n import tr
from lattice.modes.glitch import APP_NAME
from lattice.modes.glitch import presets as preset_tools
from lattice.modes.glitch.actions import (
    build_actions,
    build_menus,
    handle_drag_enter,
    handle_drop,
)
from lattice.modes.glitch.bridge_actions import DEFAULT_HOST
from lattice.modes.glitch.bridge_controller import BridgeController
from lattice.modes.glitch.document import DocumentError, RenderContext, load_image
from lattice.modes.glitch.effect_rows import EffectRows
from lattice.modes.glitch.effects_panel import EffectsPanel
from lattice.modes.glitch.export_actions import ExportController
from lattice.modes.glitch.mask_panel import MaskPanel
from lattice.modes.glitch.preset_panel import PresetPanel
from lattice.modes.glitch.seed_panel import SeedPanel
from lattice.modes.glitch.stack import EffectSlot, EffectStack
from lattice.modes.glitch.window_bridge import BridgeMixin
from lattice.modes.glitch.worker import GlitchWorker
from lattice.pipeline import PipelineSpec
from lattice.preset import Preset
from lattice.registry import list_effects
from lattice.seed import SeedController
from lattice.types import RGB8, Image
from lattice.ui import (
    BridgeStatusDot,
    EmptyState,
    PresetIndicator,
    PreviewCanvas,
    PreviewResult,
    RendererPanel,
    oversize_message,
    preview_proxy,
)
from lattice.ui.actions import attach_send_to
from lattice.ui.inspector import (
    BottomBar,
    Inspector,
    IntSlider,
    StepCombo,
    dock_inspector,
    linear,
)
from lattice.ui.mutate import mutate_glitch, randomize_glitch
from lattice.ui.snapshots import SnapshotItem, SnapshotPanel
from lattice.ui.undo import UndoStack

LOGGER = logging.getLogger(__name__)
SETTINGS_NAME = "LatticeGlitch"
GEOMETRY_KEY = "geometry"
IMAGE_FILTER = "Images (*.png *.jpg *.jpeg *.bmp *.tif *.tiff *.webp);;All files (*)"
PANEL_TABS = ("Effects", "Seed", "Masks", "Presets")
STATUS_MS = 5000
STOP_MS = 5000
EMPTY_TEXT = "Open an image, or drop one here, to start glitching."
TONE = linear(-1.0, 1.0)
ACRONYMS = frozenset({"vhs", "ntsc", "crt", "sp", "lp", "ep"})


def look_name(file_name: str) -> str:
    """Turn a preset file name such as 03_vhs_ep.json into a look name: VHS EP."""
    stem = Path(file_name).stem
    head, _, rest = stem.partition("_")
    words = (rest if head.isdigit() and rest else stem).split("_")
    shown = [w.upper() if w in ACRONYMS else w for w in words]
    text = " ".join(shown)
    return text[:1].upper() + text[1:]


@dataclass
class _GlitchState:
    """Undoable document state for Glitch: spec, stack slots, seed and locked streams.

    Mask planes (pixel arrays owned by MaskPanel) stay outside undo history to keep snapshots
    lightweight; slot mask_id references are restored when the mask still exists and cleared
    cleanly if that mask was deleted.
    """

    spec: PipelineSpec
    slots: list[EffectSlot]
    seed: int
    locked_streams: dict[int, int]


class MainWindow(BridgeMixin, QMainWindow):
    """Application window owning the spec, the stack, the seeds, the masks and the bridge."""

    preview_requested = Signal(object)
    source_changed = Signal(object)
    context_changed = Signal(object)

    def __init__(self, parent: QWidget | None = None, *,
                 preset_dirs: tuple[Path, ...] | None = None) -> None:
        """Build the canvas, the docks, the status bar and the helper threads."""
        super().__init__(parent)
        self.setWindowTitle(APP_NAME)
        self.resize(1280, 800)
        self.spec: PipelineSpec = preset_tools.default_spec()
        self.effect_stack = EffectStack()
        self.controller = SeedController(self.spec.seed)
        self._fixed_streams: dict[int, int] = {}
        self._restoring_state = False
        self._mutate_rng = np.random.default_rng()
        self.undo_stack: UndoStack[_GlitchState] = UndoStack()
        self.source: Image | None = None
        self.source_path: Path | None = None
        self.worker: GlitchWorker | None = None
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
        self.bridge.absent.connect(lambda _msg: self.check_bridge())
        self.bridge.failed.connect(lambda _msg: self.check_bridge())
        self.check_bridge()
        self.effects_panel.load(self.effect_stack, self.mask_panel.mask_ids())
        self.refresh_seed_panel()
        self.sync_spec()
        self.undo_stack.reset(self._capture_state())
        self._update_undo_actions()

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
        """Create the inspector: Open and Export, Look, Effects, Adjust, then Advanced."""
        self.tabs = QTabWidget(self)
        self.tabs.setObjectName("panel_tabs")
        self.effects_panel = EffectsPanel(self.tabs)
        self.seed_panel = SeedPanel(self.tabs)
        self.mask_panel = MaskPanel(self.tabs)
        self.preset_panel = PresetPanel(preset_dirs, self.tabs)
        self.panels: dict[str, QWidget] = dict(zip(
            PANEL_TABS, (self.effects_panel, self.seed_panel, self.mask_panel,
                         self.preset_panel), strict=True,
        ))
        for name, panel in self.panels.items():
            self.tabs.addTab(panel, tr(name))
        self.renderer_panel = RendererPanel(self)
        self.renderer_panel.set_renderer(self.spec.renderer, dict(self.spec.renderer_style))
        self.inspector = Inspector(self)
        self.inspector.add_header(self.action_map["open_image"], self.action_map["export_image"],
                                  self._settings)
        self._build_simple_controls()
        advanced = self.inspector.add_section("advanced", tr("Advanced"), collapsible=True,
                                              collapsed=True)
        advanced.add(self.tabs)
        advanced.add(self.renderer_panel)
        self.dock = dock_inspector(self, self.inspector)
        self.effects_panel.changed.connect(self.on_panels_changed)
        self.renderer_panel.changed.connect(self.on_panels_changed)
        self.seed_panel.seed_changed.connect(self.set_seed)
        self.seed_panel.reroll_requested.connect(self.reroll)
        self.seed_panel.lock_changed.connect(self.toggle_lock)
        self.mask_panel.masks_changed.connect(self.on_masks_changed)
        self.mask_panel.mask_painted.connect(lambda _id: self.on_masks_changed())
        self.mask_panel.failed.connect(self.report)
        self.preset_panel.loaded.connect(self.load_preset)
        self.preset_panel.save_requested.connect(self.save_preset_to)
        self.preset_panel.failed.connect(self.report)

    def _build_simple_controls(self) -> None:
        """Build the look picker, the effect cards and the two tone sliders."""
        page = self.inspector.page
        look = self.inspector.add_section("look", tr("Look"))
        self.look_combo = StepCombo(page)
        self.look_combo.setObjectName("look_combo")
        # shortcut: the list is read once; a preset saved later shows after a restart.
        self.look_combo.set_items(
            (look_name(entry.name), entry.name) for entry in self.preset_panel.entries())
        self.look_combo.select_data(None)
        self.look_combo.combo.setPlaceholderText(tr("Choose a look…"))
        self.look_combo.activated.connect(self._on_look_chosen)
        look.add(self.look_combo)
        effects = self.inspector.add_section("effects", tr("Effects"))
        self.effect_rows = EffectRows(page)
        self.effect_rows.set_mode_color("glitch")
        self.effect_rows.params_changed.connect(self._on_row_params)
        self.effect_rows.enabled_changed.connect(self._on_row_enabled)
        self.effect_rows.remove_requested.connect(self._on_row_removed)
        effects.add(self.effect_rows)
        self.add_effect_button = QToolButton(page)
        self.add_effect_button.setObjectName("add_effect_button")
        self.add_effect_button.setText(tr("+ Add effect"))
        self.add_effect_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.add_effect_button.setSizePolicy(QSizePolicy.Policy.Expanding,
                                             QSizePolicy.Policy.Fixed)
        menu = QMenu(self.add_effect_button)
        for info in list_effects():
            menu.addAction(tr(info.name)).triggered.connect(
                lambda _c=False, effect_id=info.id: self.effects_panel.add_effect(effect_id))
        self.add_effect_button.setMenu(menu)
        effects.add(self.add_effect_button)
        adjust = self.inspector.add_section("adjust", tr("Adjust"))
        reset = adjust.add_trailing(QPushButton(tr("Reset"), page))
        reset.setObjectName("adjust_reset")
        reset.clicked.connect(self._reset_adjust)
        self.sliders = {
            "brightness": IntSlider(tr("Brightness"), -100, 100, 0, page),
            "saturation": IntSlider(tr("Saturation"), -100, 100, 0, page),
        }
        for key, slider in self.sliders.items():
            slider.setObjectName(f"simple_{key}")
            adjust.add(slider)
            slider.changed.connect(lambda value, field=key: self._on_simple_slider(field, value))

    def _on_look_chosen(self, _index: int) -> None:
        """Apply the chosen shipped look, as loading it from the Presets tab would."""
        if self.preset_panel.select_name(str(self.look_combo.current_data())):
            self.preset_panel.load_selected()

    def _on_row_params(self, index: int, params: dict) -> None:
        """Merge one card edit into its slot and render."""
        merged = dict(self.effect_stack.params_of(index))
        merged.update(params)
        self.effect_stack.set_params(index, merged)
        self.effects_panel.refresh()
        self.on_panels_changed()

    def _on_row_enabled(self, index: int, enabled: bool) -> None:
        """Switch one slot on or off and render."""
        self.effect_stack.set_enabled(index, enabled)
        self.effects_panel.refresh()
        self.on_panels_changed()

    def _on_row_removed(self, index: int) -> None:
        """Drop one slot and render."""
        self.effect_stack.remove(index)
        self.effects_panel.refresh()
        self.on_panels_changed()

    def _on_simple_slider(self, field: str, value: int) -> None:
        """Write one Adjust slider into the spec and render."""
        if self._restoring_state:
            return
        setattr(self.spec, field, TONE[1](value))
        self.on_panels_changed()

    def _reset_adjust(self) -> None:
        """Put brightness and saturation back to neutral."""
        self.spec.brightness = self.spec.saturation = 0.0
        self.on_panels_changed()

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
        """Create the glitch render worker in its own thread and connect its signals."""
        thread = QThread(self)
        worker = GlitchWorker()
        worker.moveToThread(thread)
        thread.started.connect(worker.start)
        thread.finished.connect(worker.deleteLater)
        self.context_changed.connect(worker.set_context)
        self.preview_requested.connect(worker.request_preview)
        self.source_changed.connect(worker.set_source)
        worker.preview_ready.connect(self._on_preview)
        worker.failed.connect(self.report)
        self.render_thread, self.worker = thread, worker
        thread.start()

    def shutdown(self) -> None:
        """Stop the helper threads and the bridge probe; safe to call more than once.

        The worker reference is released only once its thread has stopped: freeing a
        worker a running thread is still executing is a hard crash, not an exception.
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

    # --- spec, stack, seeds and preview --------------------------------------------

    def settings(self) -> QSettings:
        """Return the settings object the export dialog remembers its directory in."""
        return self._settings

    def render_context(self) -> RenderContext:
        """Return the immutable render snapshot: mask ids, copied planes and stream seeds."""
        count = len(self.effect_stack)
        streams = tuple(self._fixed_streams.get(i, self.controller.module_seed_for(i))
                        for i in range(count))
        return RenderContext(mask_ids=self.effect_stack.mask_ids(),
                             masks={k: v.copy() for k, v in self.mask_panel.planes().items()},
                             streams=streams)

    def sync_spec(self) -> None:
        """Mirror the stack, the controller and the renderer panel into the spec."""
        self.spec.post_effects = self.effect_stack.instances()
        self.spec.seed = self.controller.seed
        self.spec.renderer = self.renderer_panel.current()
        self.spec.renderer_style = self.renderer_panel.style_options()

    def refresh_seed_panel(self) -> None:
        """Show the current seed and one lock checkbox per stack position."""
        labels = [slot.instance.effect_id for slot in self.effect_stack.slots()]
        self.seed_panel.set_seed(self.controller.seed)
        self.seed_panel.set_modules(labels, self.controller.locked())
        self.effect_rows.load(self.effect_stack)
        self.sliders["brightness"].set_value(TONE[0](self.spec.brightness))
        self.sliders["saturation"].set_value(TONE[0](self.spec.saturation))

    def _capture_state(self) -> _GlitchState:
        """Capture an immutable snapshot of the current Glitch document for UndoStack."""
        self.sync_spec()
        locked_streams = {
            module: self._fixed_streams.get(module, self.controller.module_seed_for(module))
            for module in self.controller.locked()
        }
        return _GlitchState(
            spec=copy.deepcopy(self.spec),
            slots=self.effect_stack.slots(),
            seed=self.controller.seed,
            locked_streams=locked_streams,
        )

    def _record_state(self, *, coalesce: bool = False) -> None:
        """Push the current state onto UndoStack unless we are restoring from history."""
        if self._restoring_state:
            return
        self.undo_stack.push(self._capture_state(), coalesce=coalesce)
        self._update_undo_actions()

    def _restore_state(self, state: _GlitchState) -> None:
        """Restore a captured Glitch state without pushing a new undo entry."""
        self._restoring_state = True
        try:
            self.spec = copy.deepcopy(state.spec)
            valid_masks = set(self.mask_panel.mask_ids())
            sanitised_slots = [
                EffectSlot(
                    copy.deepcopy(slot.instance),
                    slot.mask_id if slot.mask_id in valid_masks else None,
                )
                for slot in state.slots
            ]
            self.effect_stack = EffectStack(sanitised_slots)
            self.controller = SeedController(state.seed)
            self._fixed_streams = dict(state.locked_streams)
            for module in state.locked_streams:
                self.controller.lock(module)
            self.renderer_panel.set_renderer(self.spec.renderer, dict(self.spec.renderer_style))
            self.effects_panel.load(self.effect_stack, self.mask_panel.mask_ids())
            self.sync_spec()
            self.refresh_seed_panel()
            self.indicator.pipeline_changed()
            self._request_preview()
        finally:
            self._restoring_state = False
        self._update_undo_actions()

    def _update_undo_actions(self) -> None:
        """Enable Undo and Redo actions only when history can step in that direction."""
        self.action_map["undo"].setEnabled(self.undo_stack.can_undo())
        self.action_map["redo"].setEnabled(self.undo_stack.can_redo())

    def undo(self) -> bool:
        """Step Glitch state back one undo entry."""
        state = self.undo_stack.undo()
        if state is None:
            self.status("Nothing to undo")
            self._update_undo_actions()
            return False
        self._restore_state(state)
        return True

    def redo(self) -> bool:
        """Step Glitch state forward one redo entry."""
        state = self.undo_stack.redo()
        if state is None:
            self.status("Nothing to redo")
            self._update_undo_actions()
            return False
        self._restore_state(state)
        return True

    def _should_coalesce(self) -> bool:
        """Coalesce only parameter tweaks on the same stack shape and renderer."""
        prev = self.undo_stack.current()
        if prev is None:
            return False
        if prev.spec.renderer != self.spec.renderer:
            return False
        if [slot.instance.effect_id for slot in prev.slots] != self.effect_stack.effect_ids():
            return False
        if [slot.instance.enabled for slot in prev.slots] != [
            slot.instance.enabled for slot in self.effect_stack.slots()
        ]:
            return False
        return tuple(slot.mask_id for slot in prev.slots) == self.effect_stack.mask_ids()

    def on_panels_changed(self) -> None:
        """Adopt the stack edits, record undo history, mark modified and request a preview."""
        if self._restoring_state:
            return
        self.sync_spec()
        self.refresh_seed_panel()
        self._record_state(coalesce=self._should_coalesce())
        self.indicator.pipeline_changed()
        self._request_preview()

    def on_masks_changed(self) -> None:
        """Offer the current mask ids to the stack and request a preview."""
        self.effects_panel.set_mask_ids(self.mask_panel.mask_ids())
        self.sync_spec()
        self._request_preview()

    def reroll(self) -> None:
        """Reroll the global seed; locked modules keep their streams (§18)."""
        self.controller.reroll()
        self.sync_spec()
        self.seed_panel.set_seed(self.controller.seed)
        self._record_state(coalesce=False)
        self.indicator.pipeline_changed()
        self._request_preview()
        self.status(f"Seed {self.controller.seed}")

    def set_seed(self, seed: int) -> None:
        """Adopt an explicit global seed, keeping the current locks."""
        self.controller.reroll(int(seed))
        self.sync_spec()
        self._record_state(coalesce=False)
        self.indicator.pipeline_changed()
        self._request_preview()

    def toggle_lock(self, module: int, locked: bool) -> None:
        """Freeze or release one module's stream and request a preview."""
        if locked:
            self.controller.lock(module)
        else:
            self.controller.unlock(module)
            self._fixed_streams.pop(module, None)
        self._record_state(coalesce=False)
        self._request_preview()

    def apply_preset(self, preset: Preset, announce: bool = True) -> None:
        """Adopt a whole preset: spec, stack, masks and seed, then request a preview."""
        try:
            spec = preset_tools.spec_of(preset)
            stack = preset_tools.stack_of(preset)
            planes = preset_tools.masks_of(preset)
            fixed = preset_tools.locked_streams_of(preset)
            # A preset that names no renderer reads as "pixel" (lattice.preset), so the panel
            # shows that name rather than whatever it was displaying before. Set last in the
            # try: an unknown renderer name is reported like any other preset error.
            self.renderer_panel.set_renderer(spec.renderer, dict(spec.renderer_style))
        except (OSError, ValueError, KeyError) as exc:
            self.report(f"Cannot apply preset: {exc}")
            return
        self._restoring_state = True
        try:
            self.spec = spec
            self.effect_stack = stack
            self.controller = SeedController(preset.seed)
            self._fixed_streams = fixed
            for module in fixed:
                self.controller.lock(module)
            self.mask_panel.set_planes(planes)
            self.effects_panel.load(self.effect_stack, self.mask_panel.mask_ids())
            self.sync_spec()
            self.refresh_seed_panel()
        finally:
            self._restoring_state = False
        self._record_state(coalesce=False)
        if announce:
            self.indicator.pipeline_changed()
        self._request_preview()

    def _apply_generated_spec(
        self,
        generated: PipelineSpec,
        *,
        keep_masks: bool,
        message: str,
    ) -> PipelineSpec:
        """Adopt a spec generated by Mutate or Randomize, keeping masks when asked.

        The shared path updates the spec, the stack, the seed controller, the renderer
        panel, the effects panel and the seed panel, records one undo entry, announces the
        change, requests a preview and reports the message. Masks survive only on slots
        whose effect id is kept at the same index; a freshly randomised slot starts with
        no mask.
        """
        previous = self.effect_stack.slots()
        new_slots = [
            EffectSlot(
                copy.deepcopy(inst),
                previous[idx].mask_id
                if keep_masks
                and idx < len(previous)
                and previous[idx].instance.effect_id == inst.effect_id
                else None,
            )
            for idx, inst in enumerate(generated.post_effects)
        ]
        self._restoring_state = True
        try:
            self.spec = generated
            self.effect_stack = EffectStack(new_slots)
            self.controller.reroll(generated.seed)
            self.renderer_panel.set_renderer(generated.renderer, dict(generated.renderer_style))
            self.effects_panel.load(self.effect_stack, self.mask_panel.mask_ids())
            self.sync_spec()
            self.refresh_seed_panel()
        finally:
            self._restoring_state = False
        self._record_state(coalesce=False)
        self.indicator.pipeline_changed()
        self._request_preview()
        self.status(message)
        return copy.deepcopy(self.spec)

    def mutate(self, rng: np.random.Generator | int | None = None) -> PipelineSpec:
        """Apply a smart, undoable mutation to the Glitch pipeline and effect stack."""
        self.sync_spec()
        gen = self._mutate_rng if rng is None else rng
        mutated = mutate_glitch(self.spec, gen)
        return self._apply_generated_spec(
            mutated, keep_masks=True, message="Mutated pipeline"
        )

    def randomize(self, rng: np.random.Generator | int | None = None) -> PipelineSpec:
        """Draw a whole new, undoable Glitch effect stack at random."""
        self.sync_spec()
        gen = self._mutate_rng if rng is None else rng
        randomized = randomize_glitch(self.spec, gen)
        return self._apply_generated_spec(
            randomized, keep_masks=False, message="Randomized pipeline"
        )

    def take_snapshot(self, label: str | None = None) -> SnapshotItem:
        """Capture the current Glitch state and preview thumbnail into the snapshots panel."""
        state = self._capture_state()
        thumb = self.canvas.after_qimage()
        if thumb is None and self.source is not None:
            thumb = preview_proxy(self.source)
        metadata = {
            "slots": state.slots,
            "seed": state.seed,
            "locked_streams": state.locked_streams,
        }
        item = self.snapshot_panel.add_snapshot(
            state.spec, thumb, label=label, metadata=metadata
        )
        self.status(f"Saved {item.label}")
        return item

    def restore_snapshot(self, snapshot_id: int) -> bool:
        """Restore one stored snapshot onto Glitch and push it onto UndoStack."""
        item = self.snapshot_panel.store.get(snapshot_id)
        if item is None:
            return False
        slots = item.metadata.get("slots")
        if slots is None:
            slots = [EffectSlot(copy.deepcopy(inst), None) for inst in item.spec.post_effects]
        seed = int(item.metadata.get("seed", item.spec.seed))
        locked_streams = dict(item.metadata.get("locked_streams", {}))
        state = _GlitchState(
            spec=copy.deepcopy(item.spec),
            slots=copy.deepcopy(slots),
            seed=seed,
            locked_streams=locked_streams,
        )
        self._restore_state(state)
        self._record_state(coalesce=False)
        self.status(f"Restored {item.label}")
        return True

    def load_preset(self, preset: Preset) -> None:
        """Load a preset from the browser; the indicator names it as freshly applied."""
        self.apply_preset(preset, announce=False)
        path = self.preset_panel.selected_path()
        self.look_combo.select_data(None if path is None else path.name)
        self.indicator.set_preset(None if path is None else path.name)
        self.indicator.set_image_loaded(self.source is not None)

    def _request_preview(self) -> None:
        """Ask the worker for a preview of the current document, when an image is loaded."""
        if self.source is not None:
            self.context_changed.emit(self.render_context())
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
        self.mask_panel.set_source(image)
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

    def _on_preview(self, result: PreviewResult) -> None:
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

    def export_dialog(self) -> None:
        """Open the shared full-resolution export dialog."""
        self.exporter.dialog()

    def export_to(self, path: str | Path) -> dict:
        """Write the current render to path as PNG."""
        return self.exporter.to(path)

    def save_preset_to(self, path: str | Path) -> None:
        """Write the current document as a v3 preset and remember it as the applied one."""
        self.exporter.save_preset(str(path))

    def render_full(self, image: Image, spec: PipelineSpec) -> RGB8:
        """Render spec on image through the function the CLI calls (G9)."""
        return self.exporter.render_full(image, spec)

    def render_current_full(self) -> RGB8 | None:
        """Render the current document at full resolution, or return None without a source."""
        if self.source is None:
            self.status("Load an image before sending.")
            return None
        self.sync_spec()
        return self.render_full(self.source, copy.deepcopy(self.spec))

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
        attach_send_to(self, "glitch", targets, handler)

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
        handle_drag_enter(self, event)

    def dropEvent(self, event: QDropEvent) -> None:
        """Open the first image of a drop, or report that the drop was ignored."""
        handle_drop(self, event)


__all__ = ["MainWindow", "PANEL_TABS"]
