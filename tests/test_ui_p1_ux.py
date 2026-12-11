"""Tests for P1.1 exploration UX: draggable split-view, unified UndoStack, Mutate and Snapshots."""

from __future__ import annotations

import copy
import os
from collections.abc import Iterator
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np  # noqa: E402
import pytest  # noqa: E402
from PySide6.QtCore import QEvent, QPointF, QSettings, Qt  # noqa: E402
from PySide6.QtGui import QColor, QImage, QMouseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication, QGraphicsPixmapItem, QToolButton  # noqa: E402

import lattice.dither  # noqa: E402,F401
import lattice.effects  # noqa: E402,F401
import lattice.renderers  # noqa: E402,F401
from lattice.bridge.designcraft import DesignCraftClient  # noqa: E402
from lattice.bridge.photocraft import PhotoCraftClient  # noqa: E402
from lattice.i18n import tr  # noqa: E402
from lattice.modes.dither.ui import commands as dither_commands  # noqa: E402
from lattice.modes.dither.ui.main_window import MainWindow as DitherWindow  # noqa: E402
from lattice.modes.glitch.window import MainWindow as GlitchWindow  # noqa: E402
from lattice.modes.glyph.window import MainWindow as GlyphWindow  # noqa: E402
from lattice.pipeline import EffectInstance, PaletteSpec, PipelineSpec, render  # noqa: E402
from lattice.registry import get_effect  # noqa: E402
from lattice.renderers.options import clean, defaults_for, specs_for  # noqa: E402
from lattice.ui import PreviewResult  # noqa: E402
from lattice.ui import worker as worker_module  # noqa: E402
from lattice.ui.canvas import PreviewCanvas  # noqa: E402
from lattice.ui.mutate import (  # noqa: E402
    BRIGHTNESS_RANGE,
    CONTRAST_RANGE,
    DITHER_PIXEL_SIZES,
    GAMMA_RANGE,
    GLYPH_PIXEL_SIZES,
    GLYPH_RENDERERS,
    SATURATION_RANGE,
    _mutate_effect_params,
    _randomize_glyph_style,
    mutate_dither,
    mutate_glitch,
    mutate_glyph,
    randomize_dither,
    randomize_glitch,
    randomize_glyph,
)
from lattice.ui.snapshots import SnapshotPanel, SnapshotStore, to_thumbnail_qimage  # noqa: E402
from lattice.ui.undo import UNDO_DEPTH, UndoStack  # noqa: E402
from lattice.window import MODES  # noqa: E402
from lattice.window import MainWindow as UnifiedWindow  # noqa: E402

RED = (255, 0, 0)
BLUE = (0, 0, 255)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    """Return the shared offscreen QApplication."""
    app = QApplication.instance()
    return app if isinstance(app, QApplication) else QApplication([])


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolate QSettings and config/data dirs inside tmp_path and disable host probing."""
    monkeypatch.setattr(PhotoCraftClient, "discover", lambda *a, **kw: None)
    monkeypatch.setattr(DesignCraftClient, "discover", lambda *a, **kw: None)
    monkeypatch.setattr(worker_module, "version_status", lambda: "tested")
    monkeypatch.setattr(worker_module, "installed_photocraft_version", lambda: None)
    original_config = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    config_dir = tmp_path / "xdg_config"
    data_dir = tmp_path / "xdg_data"
    local_dir = tmp_path / "local_appdata"
    config_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    local_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_dir))
    monkeypatch.setenv("XDG_DATA_HOME", str(data_dir))
    monkeypatch.setenv("LOCALAPPDATA", str(local_dir))
    monkeypatch.setenv("APPDATA", str(local_dir))
    QSettings.setPath(
        QSettings.Format.NativeFormat, QSettings.Scope.UserScope, str(config_dir)
    )
    try:
        yield config_dir
    finally:
        QSettings.setPath(
            QSettings.Format.NativeFormat, QSettings.Scope.UserScope, original_config
        )


@pytest.fixture
def unified_window(qapp: QApplication, isolated_env: Path) -> Iterator[UnifiedWindow]:
    """Build an isolated unified Lattice window and shut it down cleanly at teardown."""
    win = UnifiedWindow()
    win.show()
    QApplication.processEvents()
    if os.name != "nt":  # Windows stores QSettings in the registry: setPath is ignored.
        assert Path(win._settings.fileName()).is_relative_to(isolated_env)
    try:
        yield win
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        QApplication.processEvents()


@pytest.fixture
def canvas(qapp: QApplication) -> Iterator[PreviewCanvas]:
    """Return a shown PreviewCanvas of a fixed size."""
    view = PreviewCanvas()
    view.resize(240, 200)
    view.show()
    QApplication.processEvents()
    yield view
    view.close()


def _solid(height: int, width: int, rgb: tuple[int, int, int]) -> np.ndarray:
    image = np.zeros((height, width, 3), dtype=np.uint8)
    image[:, :] = rgb
    return image


def _gradient(height: int = 32, width: int = 40) -> np.ndarray:
    ys, xs = np.mgrid[0:height, 0:width].astype(np.float32)
    u = xs / max(1, width - 1)
    v = ys / max(1, height - 1)
    return np.ascontiguousarray(
        np.stack([0.1 + 0.8 * u, 0.1 + 0.8 * v, 0.9 - 0.7 * u * v], axis=2),
        dtype=np.float32,
    )


def _pixmap_image(canvas: PreviewCanvas) -> QImage:
    items = [i for i in canvas.scene().items() if isinstance(i, QGraphicsPixmapItem)]
    assert len(items) == 1
    return items[0].pixmap().toImage()


def _mouse(
    kind: QEvent.Type,
    x: float,
    y: float,
    button: Qt.MouseButton,
    buttons: Qt.MouseButton | None = None,
) -> QMouseEvent:
    pt = QPointF(x, y)
    held = button if buttons is None else buttons
    return QMouseEvent(kind, pt, pt, button, held, Qt.KeyboardModifier.NoModifier)


# --- 1. Draggable split-view ------------------------------------------------------


def test_split_view_ratio_clamping_and_toggle(canvas: PreviewCanvas) -> None:
    """set_split_ratio clamps to [0, 1], updates the pixel curtain, and toggle restores mode."""
    canvas.set_original(_solid(4, 10, BLUE))
    canvas.set_image(_solid(4, 10, RED))
    assert canvas.split_mode() is False
    assert canvas.split_ratio() == pytest.approx(0.5)

    canvas.set_split_mode(True)
    assert canvas.split_mode() is True
    assert canvas.mode() == "split"

    # Ratio 0.2 -> first 2 columns BLUE, remaining 8 columns RED.
    seen: list[float] = []
    canvas.split_ratio_changed.connect(seen.append)
    canvas.set_split_ratio(0.2)
    assert canvas.split_ratio() == pytest.approx(0.2)
    assert seen == [pytest.approx(0.2)]
    img = _pixmap_image(canvas)
    assert img.pixelColor(1, 0) == QColor(*BLUE)
    assert img.pixelColor(2, 0) == QColor(*RED)

    # Clamping beyond [0.0, 1.0].
    canvas.set_split_ratio(-0.5)
    assert canvas.split_ratio() == pytest.approx(0.0)
    assert _pixmap_image(canvas).pixelColor(0, 0) == QColor(*RED)

    canvas.set_split_ratio(1.8)
    assert canvas.split_ratio() == pytest.approx(1.0)
    assert _pixmap_image(canvas).pixelColor(9, 0) == QColor(*BLUE)

    # Toggle off returns to prior non-split mode ("after").
    assert canvas.toggle_split_mode() is False
    assert canvas.mode() == "after"
    assert canvas.toggle_split_mode() is True
    assert canvas.mode() == "split"


def test_split_view_mouse_hover_drag_and_pan_coexistence(canvas: PreviewCanvas) -> None:
    """Dragging near the divider moves split_ratio without panning; dragging elsewhere pans."""
    canvas.set_original(_solid(100, 100, BLUE))
    canvas.set_image(_solid(100, 100, RED))
    canvas.set_zoom(4.0)
    canvas.set_split_mode(True)
    canvas.set_split_ratio(0.5)
    QApplication.processEvents()

    viewport = canvas.viewport()
    hbar = canvas.horizontalScrollBar()
    assert hbar.maximum() > 0
    hbar.setValue(hbar.maximum() // 2)
    scroll_before = hbar.value()

    # Locate the divider in viewport coordinates.
    line_vp = canvas.mapFromScene(QPointF(50.0, 50.0))

    # Hovering near the divider shows SizeHorCursor.
    QApplication.sendEvent(
        viewport,
        _mouse(
            QEvent.Type.MouseMove,
            float(line_vp.x()),
            float(line_vp.y()),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.NoButton,
        ),
    )
    assert canvas.cursor().shape() == Qt.CursorShape.SizeHorCursor

    # Left drag on the divider shifts split_ratio right without moving the scrollbar.
    target_vp = canvas.mapFromScene(QPointF(65.0, 50.0))
    left = Qt.MouseButton.LeftButton
    QApplication.sendEvent(
        viewport, _mouse(QEvent.Type.MouseButtonPress, float(line_vp.x()), float(line_vp.y()), left)
    )
    QApplication.sendEvent(
        viewport,
        _mouse(QEvent.Type.MouseMove, float(target_vp.x()), float(target_vp.y()), left),
    )
    QApplication.sendEvent(
        viewport,
        _mouse(QEvent.Type.MouseButtonRelease, float(target_vp.x()), float(target_vp.y()), left),
    )
    assert canvas.split_ratio() == pytest.approx(0.65, abs=0.05)
    assert hbar.value() == scroll_before

    # Left drag well away from the divider still pans horizontally.
    far_vp = canvas.mapFromScene(QPointF(30.0, 50.0))
    QApplication.sendEvent(
        viewport, _mouse(QEvent.Type.MouseButtonPress, float(far_vp.x()), float(far_vp.y()), left)
    )
    QApplication.sendEvent(
        viewport,
        _mouse(QEvent.Type.MouseMove, float(far_vp.x() - 25), float(far_vp.y()), left),
    )
    QApplication.sendEvent(
        viewport,
        _mouse(QEvent.Type.MouseButtonRelease, float(far_vp.x() - 25), float(far_vp.y()), left),
    )
    assert hbar.value() != scroll_before


def test_split_toggle_works_across_all_three_modes(unified_window: UnifiedWindow) -> None:
    """Shift+Space toggle_split action toggles split-view and keeps mode_split in sync."""
    for mode in MODES:
        unified_window.show_mode(mode)
        QApplication.processEvents()
        win = unified_window.windows[mode]
        action_table = win.actions if mode == "dither" else win.action_map
        assert "toggle_split" in action_table
        assert win.canvas.split_mode() is False

        action_table["toggle_split"].trigger()
        assert win.canvas.split_mode() is True
        assert action_table["mode_split"].isChecked() is True

        action_table["toggle_split"].trigger()
        assert win.canvas.split_mode() is False
        assert action_table["mode_after"].isChecked() is True


def test_split_view_edge_cases_cursor_reset_and_out_of_bounds_drag(
    canvas: PreviewCanvas,
) -> None:
    """Split handles original=None, mismatched shapes, cursor reset and out-of-bounds drag."""
    # original=None -> split degrades gracefully to after image.
    canvas.set_image(_solid(10, 10, RED))
    canvas.set_original(None)
    canvas.set_split_mode(True)
    assert _pixmap_image(canvas).pixelColor(0, 0) == QColor(*RED)

    # Mismatched shapes -> split degrades gracefully to after image.
    canvas.set_original(_solid(6, 6, BLUE))
    assert _pixmap_image(canvas).pixelColor(0, 0) == QColor(*RED)

    # Matching shapes: hover sets SizeHorCursor, leaving split mode resets cursor immediately.
    canvas.set_original(_solid(100, 100, BLUE))
    canvas.set_image(_solid(100, 100, RED))
    canvas.set_zoom(2.0)
    canvas.set_split_ratio(0.5)
    QApplication.processEvents()
    viewport = canvas.viewport()
    line_vp = canvas.mapFromScene(QPointF(50.0, 50.0))
    QApplication.sendEvent(
        viewport,
        _mouse(
            QEvent.Type.MouseMove,
            float(line_vp.x()),
            float(line_vp.y()),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.NoButton,
        ),
    )
    assert canvas.cursor().shape() == Qt.CursorShape.SizeHorCursor
    canvas.set_mode("after")
    assert canvas.cursor().shape() != Qt.CursorShape.SizeHorCursor

    # Dragging divider beyond the left and right edges clamps split_ratio to [0.0, 1.0].
    canvas.set_split_mode(True)
    QApplication.processEvents()
    line_vp = canvas.mapFromScene(QPointF(50.0, 50.0))
    left = Qt.MouseButton.LeftButton
    QApplication.sendEvent(
        viewport, _mouse(QEvent.Type.MouseButtonPress, float(line_vp.x()), float(line_vp.y()), left)
    )
    QApplication.sendEvent(
        viewport, _mouse(QEvent.Type.MouseMove, -500.0, float(line_vp.y()), left)
    )
    assert canvas.split_ratio() == pytest.approx(0.0)
    QApplication.sendEvent(
        viewport, _mouse(QEvent.Type.MouseMove, 2000.0, float(line_vp.y()), left)
    )
    assert canvas.split_ratio() == pytest.approx(1.0)
    QApplication.sendEvent(
        viewport, _mouse(QEvent.Type.MouseButtonRelease, 2000.0, float(line_vp.y()), left)
    )


def test_split_view_stays_active_across_256_and_1024_preview_stages(
    qapp: QApplication, isolated_env: Path
) -> None:
    """Glitch and Glyph keep the split curtain active on both 256 px and 1024 px stages."""
    for window_cls in (GlitchWindow, GlyphWindow):
        win = window_cls()
        try:
            win.canvas.set_split_mode(True)
            win.canvas.set_split_ratio(0.5)

            for side in (256, 1024):
                orig = _solid(side // 2, side, BLUE)
                rendered = _solid(side // 2, side, RED)
                win._on_preview(PreviewResult(1, rendered, orig, 0.01, max_side=side))
                img = _pixmap_image(win.canvas)
                assert img.width() == side
                assert img.pixelColor(0, 0) == QColor(*BLUE)
                assert img.pixelColor(side - 1, 0) == QColor(*RED)
        finally:
            win.shutdown()
            win.close()


# --- 2. Shared UndoStack on Glitch and Glyph -------------------------------------


def test_shared_undo_stack_generic_and_reexported() -> None:
    """UndoStack lives in lattice.ui.undo, supports clear(), and is reused by dither commands."""
    assert dither_commands.UndoStack is UndoStack
    assert dither_commands.UNDO_DEPTH == UNDO_DEPTH

    stack: UndoStack[dict[str, int]] = UndoStack(depth=3)
    stack.reset({"v": 0})
    stack.push({"v": 1})
    stack.push({"v": 2})
    stack.push({"v": 3})
    assert len(stack) == 3
    assert stack.current() == {"v": 3}
    assert stack.undo() == {"v": 2}
    assert stack.redo() == {"v": 3}
    stack.clear()
    assert len(stack) == 0
    assert stack.can_undo() is False
    assert stack.can_redo() is False
    assert stack.current() is None


def test_glitch_undo_redo_covers_effects_seed_and_renderer(
    qapp: QApplication, isolated_env: Path
) -> None:
    """Glitch UndoStack undoes/redoes effect additions, reordering, rerolls and renderer edits."""
    win = GlitchWindow()
    try:
        assert win.action_map["undo"].isEnabled() is False
        assert win.action_map["redo"].isEnabled() is False
        initial_seed = win.controller.seed

        win.effects_panel.add_effect("noise")
        assert win.effect_stack.effect_ids() == ["noise"]
        assert win.action_map["undo"].isEnabled() is True

        win.effects_panel.add_effect("rgb_shift")
        assert win.effect_stack.effect_ids() == ["noise", "rgb_shift"]

        win.reroll()
        rerolled_seed = win.controller.seed
        assert rerolled_seed != initial_seed

        # Undo reroll -> seed restored, effects still ["noise", "rgb_shift"].
        win.action_map["undo"].trigger()
        assert win.controller.seed == initial_seed
        assert win.effect_stack.effect_ids() == ["noise", "rgb_shift"]
        assert win.action_map["redo"].isEnabled() is True

        # Undo second effect -> ["noise"].
        win.action_map["undo"].trigger()
        assert win.effect_stack.effect_ids() == ["noise"]

        # Undo first effect -> empty stack.
        win.action_map["undo"].trigger()
        assert win.effect_stack.effect_ids() == []
        assert win.action_map["undo"].isEnabled() is False

        # Redo all three steps back to the rerolled state.
        win.action_map["redo"].trigger()
        assert win.effect_stack.effect_ids() == ["noise"]
        win.action_map["redo"].trigger()
        assert win.effect_stack.effect_ids() == ["noise", "rgb_shift"]
        win.action_map["redo"].trigger()
        assert win.controller.seed == rerolled_seed
        assert win.action_map["redo"].isEnabled() is False
    finally:
        win.shutdown()
        win.close()


def test_glyph_undo_redo_covers_renderer_and_palette_changes(
    qapp: QApplication, isolated_env: Path
) -> None:
    """Glyph UndoStack undoes/redoes renderer switches and palette changes."""
    win = GlyphWindow()
    try:
        start_renderer = win.spec.renderer
        assert win.action_map["undo"].isEnabled() is False

        win.renderer_panel.set_renderer("braille", {"threshold": 0.45})
        win.on_panels_changed()
        assert win.spec.renderer == "braille"
        assert win.action_map["undo"].isEnabled() is True

        win.renderer_panel.set_renderer("quadrant", {"threshold": 0.6})
        win.on_panels_changed()
        assert win.spec.renderer == "quadrant"

        win.action_map["undo"].trigger()
        assert win.spec.renderer == "braille"
        assert win.renderer_panel.current() == "braille"

        win.action_map["undo"].trigger()
        assert win.spec.renderer == start_renderer
        assert win.action_map["undo"].isEnabled() is False

        win.action_map["redo"].trigger()
        assert win.spec.renderer == "braille"
        win.action_map["redo"].trigger()
        assert win.spec.renderer == "quadrant"
        assert win.action_map["redo"].isEnabled() is False
    finally:
        win.shutdown()
        win.close()


def test_glitch_undo_redo_locks_masks_orphans_and_renderer(
    qapp: QApplication, isolated_env: Path
) -> None:
    """Glitch Undo/Redo restores locks, streams, renderer and filters deleted orphan masks."""
    win = GlitchWindow()
    try:
        win.set_source(_gradient(24, 32))
        win.effects_panel.add_effect("noise")
        win.effects_panel.add_effect("rgb_shift")

        # Lock module 0 stream, reroll, then undo and verify lock UI + streams.
        win.seed_panel.lock_check(0).setChecked(True)
        locked_stream0 = win.render_context().streams[0]
        seed_before_reroll = win.controller.seed
        win.reroll()
        assert win.controller.seed != seed_before_reroll
        assert win.render_context().streams[0] == locked_stream0

        win.action_map["undo"].trigger()
        assert win.controller.seed == seed_before_reroll
        assert win.seed_panel.lock_check(0).isChecked() is True
        assert win.render_context().streams[0] == locked_stream0

        # Renderer change is undoable.
        win.renderer_panel.set_renderer("braille")
        win.on_panels_changed()
        assert win.spec.renderer == "braille"
        win.action_map["undo"].trigger()
        assert win.spec.renderer == "pixel"
        win.action_map["redo"].trigger()
        assert win.spec.renderer == "braille"

        # Assign a mask to slot 0, capture in undo history, then delete the mask and undo:
        # orphan mask_id must be filtered to None cleanly instead of dangling.
        mask_id = win.mask_panel.new_mask()
        win.effects_panel.set_mask_ids(win.mask_panel.mask_ids())
        win.effects_panel.list.setCurrentRow(0)
        idx = win.effects_panel.mask_box.findData(mask_id)
        assert idx >= 0
        win.effects_panel.mask_box.setCurrentIndex(idx)
        assert win.effect_stack.mask_ids()[0] == mask_id

        snap = win.take_snapshot("With Mask")
        win.effects_panel.add_effect("scanlines")
        assert len(win.effect_stack) == 3

        # Delete the mask while on the newer state, then undo back to the masked state.
        win.mask_panel.delete_active()
        assert win.mask_panel.mask_ids() == []
        win.action_map["undo"].trigger()
        assert len(win.effect_stack) == 2
        assert win.effect_stack.mask_ids()[0] is None

        # Restoring a snapshot that referenced the deleted mask also clears the orphan id.
        assert win.restore_snapshot(snap.id) is True
        assert win.effect_stack.mask_ids()[0] is None
    finally:
        win.shutdown()
        win.close()


def test_glyph_undo_redo_palette_and_ramp_chosen(
    qapp: QApplication, isolated_env: Path
) -> None:
    """Glyph Undo/Redo round-trips palette changes and glyph browser ramp choices."""
    win = GlyphWindow()
    try:
        orig_palette = copy.deepcopy(win.spec.palette)
        panel = win.palette_panel
        panel.kind.setCurrentIndex(panel.kind.findData("custom"))
        panel.colors.setText("#000000 #ff0000 #ffffff")
        assert win.spec.palette is not None
        assert win.spec.palette.source == "custom"

        win.action_map["undo"].trigger()
        assert win.spec.palette == orig_palette

        win.action_map["redo"].trigger()
        assert win.spec.palette is not None and win.spec.palette.source == "custom"

        # Choose a different ramp from the glyph browser and undo/redo it.
        before_ramp = copy.deepcopy(win.spec)
        default_ramp = defaults_for("glyph_ramp")["ramp"]
        alt_ramp = next(
            entry
            for entry in win.glyph_browser.catalogue().ramps()
            if entry.ramp not in (win.spec.renderer_style.get("ramp"), default_ramp)
        )
        win.glyph_browser.ramp_chosen.emit(alt_ramp.id)
        assert win.spec.renderer == "glyph_ramp"
        assert win.spec.renderer_style.get("ramp") == alt_ramp.ramp

        win.action_map["undo"].trigger()
        assert win.spec == before_ramp
        win.action_map["redo"].trigger()
        assert win.spec.renderer_style.get("ramp") == alt_ramp.ramp
    finally:
        win.shutdown()
        win.close()


# --- 3. Smart Mutate functions and Undo integration -------------------------------


def test_mutate_dither_deterministic_bounded_and_renderable() -> None:
    """mutate_dither is deterministic, pure, bounded and always produces renderable specs."""
    base = PipelineSpec()
    before = copy.deepcopy(base)
    img = _gradient(24, 32)

    m1 = mutate_dither(base, np.random.default_rng(123))
    m2 = mutate_dither(base, np.random.default_rng(123))
    m3 = mutate_dither(base, 456)

    assert base == before
    assert m1 == m2
    assert m1 != base
    assert m1 != m3

    for seed in range(10):
        spec = mutate_dither(base, seed)
        assert spec != base
        assert BRIGHTNESS_RANGE[0] <= spec.brightness <= BRIGHTNESS_RANGE[1]
        assert CONTRAST_RANGE[0] <= spec.contrast <= CONTRAST_RANGE[1]
        assert GAMMA_RANGE[0] <= spec.gamma <= GAMMA_RANGE[1]
        assert SATURATION_RANGE[0] <= spec.saturation <= SATURATION_RANGE[1]
        out = render(img, spec)
        assert out.shape == img.shape and out.dtype == np.uint8


def test_mutate_glyph_deterministic_and_renderable() -> None:
    """mutate_glyph is deterministic, pure, picks glyph renderers and renders cleanly."""
    base = PipelineSpec(
        renderer="glyph_ramp",
        pixel_size=8,
        palette=PaletteSpec(source="builtin", name="grey_8"),
    )
    before = copy.deepcopy(base)
    img = _gradient(32, 48)

    m1 = mutate_glyph(base, np.random.default_rng(77))
    m2 = mutate_glyph(base, np.random.default_rng(77))
    assert base == before
    assert m1 == m2
    assert m1 != base

    seen_renderers: set[str] = set()
    for seed in range(12):
        spec = mutate_glyph(base, seed)
        assert spec != base
        assert spec.renderer in GLYPH_RENDERERS
        seen_renderers.add(spec.renderer)
        out = render(img, spec)
        assert out.shape == img.shape and out.dtype == np.uint8
    assert len(seen_renderers) >= 3


def test_mutate_glitch_deterministic_handles_empty_and_keeps_bounds() -> None:
    """mutate_glitch populates an empty stack, rerolls seed and keeps params inside ParamSpec."""
    img = _gradient(24, 32)
    empty = PipelineSpec(algorithm_id=None, palette=None, post_effects=[], seed=10)
    before_empty = copy.deepcopy(empty)

    g1 = mutate_glitch(empty, np.random.default_rng(99))
    g2 = mutate_glitch(empty, np.random.default_rng(99))
    assert empty == before_empty
    assert g1 == g2
    assert g1.seed != empty.seed
    assert len(g1.post_effects) == 1
    out_empty = render(img, g1)
    assert out_empty.shape == img.shape and out_empty.dtype == np.uint8

    # With an active stack, parameters stay strictly within ParamSpec min/max.
    stacked = PipelineSpec(
        algorithm_id=None,
        palette=None,
        seed=5,
        post_effects=[
            EffectInstance("noise", {"amount": 0.2}, enabled=True),
            EffectInstance("channel_shift", {"amount": 8.0}, enabled=True),
        ],
    )
    for seed in range(8):
        mutated = mutate_glitch(stacked, seed)
        assert mutated.seed != stacked.seed
        for inst in mutated.post_effects:
            info = get_effect(inst.effect_id)
            for param in info.params:
                val = inst.params[param.id]
                if param.kind in ("float", "int"):
                    if param.min is not None:
                        assert val >= param.min
                    if param.max is not None:
                        assert val <= param.max
        out = render(img, mutated)
        assert out.shape == img.shape and out.dtype == np.uint8


def test_mutate_is_undoable_in_all_three_modes(unified_window: UnifiedWindow) -> None:
    """Mutating in Dither, Glyph and Glitch changes the spec and Ctrl+Z undoes it cleanly."""
    dither: DitherWindow = unified_window.windows["dither"]  # type: ignore[assignment]
    before_dither = copy.deepcopy(dither.spec)
    dither.mutate(rng=101)
    assert dither.spec != before_dither
    dither.actions["undo"].trigger()
    assert dither.spec == before_dither

    glyph: GlyphWindow = unified_window.windows["glyph"]  # type: ignore[assignment]
    before_glyph = copy.deepcopy(glyph.spec)
    glyph.mutate(rng=202)
    assert glyph.spec != before_glyph
    glyph.action_map["undo"].trigger()
    assert glyph.spec == before_glyph

    glitch: GlitchWindow = unified_window.windows["glitch"]  # type: ignore[assignment]
    before_glitch = copy.deepcopy(glitch.spec)
    glitch.mutate(rng=303)
    assert glitch.spec != before_glitch
    glitch.action_map["undo"].trigger()
    assert glitch.spec == before_glitch
    assert glitch.effect_stack.effect_ids() == []


def test_mutate_rejects_bool_rng_and_dither_action_trigger_advances_rng(
    unified_window: UnifiedWindow,
) -> None:
    """Bool rng raises TypeError; Dither's Mutate action advances the RNG on every trigger."""
    base = PipelineSpec()
    with pytest.raises(TypeError):
        mutate_dither(base, False)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        mutate_glyph(base, True)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        mutate_glitch(base, False)  # type: ignore[arg-type]

    # Unknown effect_id in Glitch stack is skipped cleanly without raising KeyError.
    unknown_spec = PipelineSpec(
        algorithm_id=None,
        palette=None,
        post_effects=[EffectInstance("unknown_future_effect", {"x": 1}, enabled=True)],
    )
    mutated_unknown = mutate_glitch(unknown_spec, 12)
    assert mutated_unknown.seed != unknown_spec.seed
    assert mutated_unknown.post_effects[0].effect_id == "unknown_future_effect"

    # Triggering QAction twice on Dither must NOT forward checked=False as the seed: from the
    # same base spec, a frozen seed would return the same mutation while a live RNG advances.
    dither: DitherWindow = unified_window.windows["dither"]  # type: ignore[assignment]
    base_dither = copy.deepcopy(dither.spec)
    rng_state_before = copy.deepcopy(dither._mutate_rng.bit_generator.state)
    dither.actions["mutate"].trigger()
    first = copy.deepcopy(dither.spec)
    assert dither._mutate_rng.bit_generator.state != rng_state_before
    dither._load_spec(base_dither, record=False)
    dither.actions["mutate"].trigger()
    second = copy.deepcopy(dither.spec)
    assert first != second


def test_snapshot_thumbnail_captures_after_render_in_before_and_split_modes(
    unified_window: UnifiedWindow,
) -> None:
    """Taking a snapshot in before or split mode captures the rendered (after) image."""
    for mode in MODES:
        win = unified_window.windows[mode]
        win.canvas.set_original(_solid(20, 20, BLUE))
        win.canvas.set_image(_solid(20, 20, RED))

        for view_mode in ("before", "split"):
            win.canvas.set_mode(view_mode)
            item = win.take_snapshot(f"{mode}_{view_mode}")
            assert isinstance(item.thumbnail, QImage)
            # Every pixel of the thumbnail must come from the RED after image, not BLUE before.
            assert item.thumbnail.pixelColor(0, 0) == QColor(*RED)
            assert item.thumbnail.pixelColor(item.thumbnail.width() - 1, 0) == QColor(*RED)


# --- 4. SnapshotStore, SnapshotPanel and 3-mode integration -----------------------


def test_snapshot_store_capacity_isolation_and_removal() -> None:
    """SnapshotStore caps entries, isolates specs by deepcopy, removes and clears cleanly."""
    store = SnapshotStore(max_items=3)
    specs = []
    ids = []
    for step in range(5):
        spec = PipelineSpec(pixel_size=step + 1)
        specs.append(spec)
        item = store.add(spec, _solid(8, 8, RED))
        ids.append(item.id)
        # Mutating caller's spec after adding must not leak into store.
        spec.pixel_size = 32

    assert len(store) == 3
    assert [it.id for it in store.items()] == ids[-3:]
    kept = store.get(ids[-1])
    assert kept is not None
    assert kept.spec.pixel_size == 5
    kept.spec.pixel_size = 1
    again = store.get(ids[-1])
    assert again is not None and again.spec.pixel_size == 5

    assert store.remove(ids[-2]) is True
    assert store.remove(9999) is False
    assert len(store) == 2

    store.clear()
    assert len(store) == 0


def test_snapshot_panel_capture_click_delete_and_clear(qapp: QApplication) -> None:
    """SnapshotPanel renders thumbnails, emits on 1-click, deletes selected and clears."""
    store = SnapshotStore(max_items=4)
    assert store.next_label() == "Snapshot 1"
    panel = SnapshotPanel(store=store)
    panel.show()
    QApplication.processEvents()
    try:
        requested: list[bool] = []
        selected: list[int] = []
        panel.snapshot_requested.connect(lambda: requested.append(True))
        panel.snapshot_selected.connect(selected.append)

        panel.take_button.click()
        assert requested == [True]

        first = panel.add_snapshot(PipelineSpec(pixel_size=2), _solid(16, 16, BLUE))
        assert store.next_label() == "Snapshot 2"
        second = panel.add_snapshot(PipelineSpec(pixel_size=6), to_thumbnail_qimage(None))
        assert panel.count() == 2
        assert panel.list_widget.count() == 2
        assert panel.clear_button.isEnabled() is True

        # Clicking the first thumbnail emits snapshot_selected(first.id).
        item0 = panel.list_widget.item(0)
        panel.list_widget.itemClicked.emit(item0)
        assert selected == [first.id]

        # Delete selected item.
        panel.list_widget.setCurrentRow(0)
        assert panel.delete_selected() is True
        assert panel.count() == 1
        assert [it.id for it in panel.store.items()] == [second.id]

        # Clear empties everything and disables Clear.
        panel.clear_snapshots()
        assert panel.count() == 0
        assert panel.clear_button.isEnabled() is False
    finally:
        panel.close()


def test_snapshots_capture_and_restore_in_all_three_modes(
    unified_window: UnifiedWindow,
) -> None:
    """Snapshots capture and 1-click restore pipeline state across Dither, Glyph and Glitch."""
    # Dither
    dither: DitherWindow = unified_window.windows["dither"]  # type: ignore[assignment]
    dither_spec0 = copy.deepcopy(dither.spec)
    snap_d = dither.take_snapshot("Base Dither")
    dither.mutate(rng=11)
    assert dither.spec != dither_spec0
    dither.snapshot_panel.list_widget.itemClicked.emit(dither.snapshot_panel.list_widget.item(0))
    assert dither.spec == dither_spec0
    assert dither.snapshot_panel.store.get(snap_d.id) is not None

    # Glyph
    glyph: GlyphWindow = unified_window.windows["glyph"]  # type: ignore[assignment]
    glyph_spec0 = copy.deepcopy(glyph.spec)
    glyph.take_snapshot("Base Glyph")
    glyph.mutate(rng=22)
    assert glyph.spec != glyph_spec0
    glyph.snapshot_panel.list_widget.itemClicked.emit(glyph.snapshot_panel.list_widget.item(0))
    assert glyph.spec == glyph_spec0

    # Glitch
    glitch: GlitchWindow = unified_window.windows["glitch"]  # type: ignore[assignment]
    glitch.effects_panel.add_effect("noise")
    glitch_ids0 = list(glitch.effect_stack.effect_ids())
    glitch_seed0 = glitch.controller.seed
    glitch.take_snapshot("Noise Only")
    glitch.effects_panel.add_effect("rgb_shift")
    glitch.reroll()
    assert glitch.effect_stack.effect_ids() == ["noise", "rgb_shift"]
    glitch.snapshot_panel.list_widget.itemClicked.emit(glitch.snapshot_panel.list_widget.item(0))
    assert glitch.effect_stack.effect_ids() == glitch_ids0
    assert glitch.controller.seed == glitch_seed0


def test_snapshots_dock_is_non_intrusive_on_laptop_and_desktop_layouts(
    unified_window: UnifiedWindow,
) -> None:
    """Snapshots dock starts hidden and never squeezes canvas or breaks 1366x768 fit."""
    unified_window.resize(1440, 900)
    unified_window.show_mode("dither")
    QApplication.processEvents()
    dither = unified_window.windows["dither"]
    assert dither.snapshots_dock.isHidden() is True
    assert dither.canvas.width() > unified_window.width() // 2

    unified_window.resize(1366, 768)
    for mode in MODES:
        unified_window.show_mode(mode)
        QApplication.processEvents()
        assert unified_window.windows[mode].snapshots_dock.isHidden() is True
        assert unified_window.height() <= 768


# --- 5. Randomize is a full draw, Mutate a gentle variation -----------------------


def _assert_effect_params_within_bounds(inst: EffectInstance) -> None:
    """Assert every parameter of one effect stays inside its ParamSpec bounds/choices."""
    info = get_effect(inst.effect_id)
    for param in info.params:
        value = inst.params[param.id]
        if param.kind in ("float", "int"):
            if param.min is not None:
                assert value >= param.min
            if param.max is not None:
                assert value <= param.max
        elif param.kind == "choice":
            assert value in param.choices
        elif param.kind == "bool":
            assert isinstance(value, bool)


def test_randomize_dither_deterministic_pure_bounded_and_renderable() -> None:
    """randomize_dither draws a new full combination, valid, bounded and renderable."""
    base = PipelineSpec()
    before = copy.deepcopy(base)
    img = _gradient(24, 32)

    first = randomize_dither(base, np.random.default_rng(7))
    second = randomize_dither(base, np.random.default_rng(7))
    assert base == before
    assert first == second
    assert first != base

    seen_effects: set[str] = set()
    effects_total = 0
    for seed in range(24):
        spec = randomize_dither(base, seed)
        assert spec.algorithm_id is not None
        assert spec.palette is not None
        assert spec.algorithm_params
        assert spec.pixel_size in DITHER_PIXEL_SIZES
        assert BRIGHTNESS_RANGE[0] <= spec.brightness <= BRIGHTNESS_RANGE[1]
        assert CONTRAST_RANGE[0] <= spec.contrast <= CONTRAST_RANGE[1]
        assert GAMMA_RANGE[0] <= spec.gamma <= GAMMA_RANGE[1]
        assert SATURATION_RANGE[0] <= spec.saturation <= SATURATION_RANGE[1]
        effects_total += len(spec.post_effects)
        for inst in spec.post_effects:
            _assert_effect_params_within_bounds(inst)
            seen_effects.add(inst.effect_id)
            if inst.effect_id == "crt":
                assert inst.params["output_width"] == 0
            if inst.effect_id == "pixel_sort":
                assert inst.params["black"] < inst.params["white"]
            if inst.effect_id == "wipe":
                assert inst.params["progress"] <= 0.75
        out = render(img, spec)
        assert out.shape == img.shape and out.dtype == np.uint8

    assert effects_total > 0
    assert len(seen_effects) >= 4


def test_randomize_glyph_deterministic_pure_rich_and_renderable() -> None:
    """randomize_glyph draws valid styles, both quantised and continuous, and renders."""
    base = PipelineSpec(
        renderer="braille",
        pixel_size=8,
        palette=PaletteSpec(source="builtin", name="grey_8"),
    )
    before = copy.deepcopy(base)
    img = _gradient(32, 48)

    first = randomize_glyph(base, np.random.default_rng(31))
    second = randomize_glyph(base, np.random.default_rng(31))
    assert base == before
    assert first == second
    assert first != base

    seen_renderers: set[str] = set()
    seen_modes: set[str] = set()
    coloured = 0
    quantised = 0
    continuous = 0
    for seed in range(32):
        spec = randomize_glyph(base, seed)
        assert spec.renderer in GLYPH_RENDERERS
        assert spec.pixel_size in GLYPH_PIXEL_SIZES
        assert isinstance(spec.renderer_style, dict)
        if spec.palette is None:
            continuous += 1
            assert spec.algorithm_id is None and spec.algorithm_params == {}
        else:
            quantised += 1
            assert spec.algorithm_id is not None and spec.algorithm_params
        style = spec.renderer_style
        if "fg" in style or "bg" in style:
            coloured += 1
            for key in ("fg", "bg"):
                assert style[key].startswith("#") and len(style[key]) == 7
        if "mode" in style:
            seen_modes.add(style["mode"])
        seen_renderers.add(spec.renderer)
        out = render(img, spec)
        assert out.shape == img.shape and out.dtype == np.uint8

    assert len(seen_renderers) >= 3
    assert coloured > 0
    assert len(seen_modes) >= 2
    assert quantised > 0 and continuous > 0


def test_randomize_glitch_deterministic_pure_distinct_effects_and_renderable() -> None:
    """randomize_glitch replaces the stack with 1 to 4 distinct real effects, renderer kept."""
    base = PipelineSpec(
        algorithm_id=None,
        palette=None,
        seed=5,
        renderer="braille",
        renderer_style={"threshold": 0.4},
    )
    before = copy.deepcopy(base)
    img = _gradient(24, 32)

    first = randomize_glitch(base, np.random.default_rng(13))
    second = randomize_glitch(base, np.random.default_rng(13))
    assert base == before
    assert first == second
    assert first != base

    seen_effects: set[str] = set()
    sizes: set[int] = set()
    for seed in range(48):
        spec = randomize_glitch(base, seed)
        assert spec.renderer == base.renderer
        assert spec.renderer_style == base.renderer_style
        assert spec.seed != base.seed
        assert 1 <= len(spec.post_effects) <= 4
        ids = [inst.effect_id for inst in spec.post_effects]
        assert len(ids) == len(set(ids))
        sizes.add(len(spec.post_effects))
        for inst in spec.post_effects:
            _assert_effect_params_within_bounds(inst)
            seen_effects.add(inst.effect_id)
            if inst.effect_id == "crt":
                assert inst.params["output_width"] == 0
        out = render(img, spec)
        assert out.shape == img.shape and out.dtype == np.uint8

    assert len(seen_effects) >= 12
    assert sizes == {1, 2, 3, 4}


def test_randomize_rejects_bool_rng_like_mutate() -> None:
    """Every randomize helper rejects a bool seed with TypeError and stays pure."""
    base = PipelineSpec()
    with pytest.raises(TypeError):
        randomize_dither(base, False)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        randomize_glyph(base, True)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        randomize_glitch(base, False)  # type: ignore[arg-type]


def test_mutate_glitch_keeps_evolving_the_stack_composition() -> None:
    """Repeated mutate_glitch calls vary the stack shape instead of freezing on one effect."""
    img = _gradient(24, 32)
    spec = PipelineSpec(algorithm_id=None, palette=None, seed=1)
    compositions: set[tuple[str, ...]] = set()

    for seed in range(40):
        spec = mutate_glitch(spec, seed)
        assert 1 <= len(spec.post_effects) <= 4
        for inst in spec.post_effects:
            _assert_effect_params_within_bounds(inst)
        compositions.add(tuple(inst.effect_id for inst in spec.post_effects))
        out = render(img, spec)
        assert out.shape == img.shape and out.dtype == np.uint8

    assert len(compositions) >= 3
    assert any(len(comp) > 1 for comp in compositions)


def test_mutate_glitch_reactivates_a_fully_disabled_stack() -> None:
    """A stack whose every effect is disabled still mutates into one visible effect."""
    spec = PipelineSpec(
        algorithm_id=None,
        palette=None,
        seed=4,
        post_effects=[EffectInstance("noise", {"amount": 0.2}, enabled=False)],
    )
    before = copy.deepcopy(spec)

    for seed in range(12):
        mutated = mutate_glitch(spec, seed)
        assert any(inst.enabled for inst in mutated.post_effects)

    assert spec == before


def test_mutate_glitch_replaces_a_single_effect_stack_from_size_one() -> None:
    """A one-effect stack can be replaced at size 1, and never by the same effect."""
    base = PipelineSpec(
        algorithm_id=None,
        palette=None,
        seed=9,
        post_effects=[EffectInstance("noise", {"amount": 0.2}, enabled=True)],
    )
    replaced: list[str] = []

    for seed in range(60):
        mutated = mutate_glitch(base, seed)
        assert 1 <= len(mutated.post_effects) <= 4
        if len(mutated.post_effects) == 1:
            # Size 1 only survives a replace: an add would make it two.
            effect_id = mutated.post_effects[0].effect_id
            if effect_id != "noise":
                replaced.append(effect_id)

    assert replaced


@pytest.mark.parametrize("renderer", ["plotter", "stroke", "placed"])
def test_randomize_glyph_style_handles_renderers_outside_the_table(renderer: str) -> None:
    """Renderers missing from the hand-written branches draw valid OptionSpec values."""
    allowed = {spec.key for spec in specs_for(renderer)}
    assert allowed

    for seed in (1, 2, 3):
        style = _randomize_glyph_style(renderer, np.random.default_rng(seed))
        assert isinstance(style, dict)
        assert set(style) <= allowed
        assert clean(renderer, style) == style


def test_mutate_effect_params_keeps_pixel_sort_band_non_empty() -> None:
    """A late pixel_sort perturbation never inverts black above white."""
    for seed in range(40):
        mutated = _mutate_effect_params(
            "pixel_sort", {"black": 0.49, "white": 0.51}, np.random.default_rng(seed)
        )
        assert float(mutated["black"]) < float(mutated["white"])
        assert 0.0 <= float(mutated["black"]) <= 1.0
        assert 0.0 <= float(mutated["white"]) <= 1.0


def test_randomize_is_undoable_in_all_three_modes(unified_window: UnifiedWindow) -> None:
    """Randomizing in Dither, Glyph and Glitch changes the pipeline and Ctrl+Z undoes it."""
    dither: DitherWindow = unified_window.windows["dither"]  # type: ignore[assignment]
    before_dither = copy.deepcopy(dither.spec)
    dither.randomize(rng=111)
    assert dither.spec != before_dither
    dither.actions["undo"].trigger()
    assert dither.spec == before_dither

    glyph: GlyphWindow = unified_window.windows["glyph"]  # type: ignore[assignment]
    before_glyph = copy.deepcopy(glyph.spec)
    glyph.randomize(rng=222)
    assert glyph.spec != before_glyph
    glyph.action_map["undo"].trigger()
    assert glyph.spec == before_glyph

    glitch: GlitchWindow = unified_window.windows["glitch"]  # type: ignore[assignment]
    before_glitch = copy.deepcopy(glitch.spec)
    glitch.randomize(rng=333)
    assert glitch.spec != before_glitch
    assert glitch.effect_stack.effect_ids() != []
    glitch.action_map["undo"].trigger()
    assert glitch.spec == before_glitch
    assert glitch.effect_stack.effect_ids() == []


def test_randomize_dither_action_trigger_advances_rng(unified_window: UnifiedWindow) -> None:
    """Dither's Randomize action must advance the live RNG, never pass checked=False as seed."""
    dither: DitherWindow = unified_window.windows["dither"]  # type: ignore[assignment]
    base_dither = copy.deepcopy(dither.spec)
    rng_state_before = copy.deepcopy(dither._mutate_rng.bit_generator.state)
    dither.actions["randomize"].trigger()
    first = copy.deepcopy(dither.spec)
    assert dither._mutate_rng.bit_generator.state != rng_state_before
    dither._load_spec(base_dither, record=False)
    dither.actions["randomize"].trigger()
    second = copy.deepcopy(dither.spec)
    assert first != second


def test_dither_randomize_and_mutate_lead_the_bottom_bar_and_the_edit_menu(
    unified_window: UnifiedWindow,
) -> None:
    """Randomize and Mutate stay one click away, before presets and zooms in the menus.

    The toolbar is gone: exploration moved to the bottom bar, and the menus keep the same
    precedence: Edit (Randomize, Mutate) is read before View (zoom), presets stay in File,
    and Snapshots is in View.
    """
    dither: DitherWindow = unified_window.windows["dither"]  # type: ignore[assignment]
    assert [action.text() for action in dither.menuBar().actions()] == [
        tr("File"), tr("Edit"), tr("View")
    ]
    edit = [action.objectName() for action in dither.commands.edit_menu.actions()]
    assert edit.index("randomize") < edit.index("mutate")
    file_names = [action.objectName() for action in dither.commands.file_menu.actions()]
    assert "load_preset" in file_names and "save_preset" in file_names
    assert "randomize" not in file_names and "mutate" not in file_names
    view = [action.objectName() for action in dither.view_menu.actions()]
    assert "snapshots" in view and "zoom_fit" in view

    # The bottom bar carries the two exploration buttons, at the centre, always visible.
    bar = dither.bottom_bar
    assert dither.statusBar() is bar
    names = [widget.objectName() for widget in bar.findChildren(QToolButton)]
    assert "randomize_button" in names and "mutate_button" in names
    assert names.index("randomize_button") < names.index("mutate_button")
