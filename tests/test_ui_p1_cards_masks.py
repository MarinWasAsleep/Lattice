"""Tests for P1.6B: card compositing controls, procedural masks and canvas mask painting."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication

import lattice.effects  # noqa: F401
from lattice import mask as mask_module
from lattice.blend import BLEND_MODES
from lattice.modes.glitch.effect_rows import BLEND_MODE_LABELS, EffectCard, EffectRows
from lattice.modes.glitch.mask_painter import quantize
from lattice.modes.glitch.mask_panel import NO_SOURCE, MaskPanel
from lattice.modes.glitch.stack import EffectStack
from lattice.ui.canvas import PreviewCanvas


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    """Return the shared offscreen QApplication."""
    app = QApplication.instance()
    return app if isinstance(app, QApplication) else QApplication([])


@pytest.fixture
def rows(qapp: QApplication) -> EffectRows:
    """Return a shown EffectRows over an empty stack."""
    widget = EffectRows()
    widget.resize(320, 480)
    widget.show()
    QApplication.processEvents()
    try:
        yield widget
    finally:
        widget.close()
        widget.deleteLater()
        QApplication.processEvents()


@pytest.fixture
def panel(qapp: QApplication) -> MaskPanel:
    """Return a shown MaskPanel with no source or masks."""
    widget = MaskPanel()
    widget.show()
    QApplication.processEvents()
    try:
        yield widget
    finally:
        widget.close()
        widget.deleteLater()
        QApplication.processEvents()


@pytest.fixture
def canvas(qapp: QApplication) -> PreviewCanvas:
    """Return a shown PreviewCanvas of fixed size."""
    view = PreviewCanvas()
    view.resize(240, 200)
    view.show()
    QApplication.processEvents()
    try:
        yield view
    finally:
        view.close()
        view.deleteLater()
        QApplication.processEvents()


def _stack() -> EffectStack:
    """Return a two-effect stack for card tests."""
    stack = EffectStack()
    stack.add("noise", {"amount": 0.2})
    stack.add("pixel_sort", {"direction": "angle", "angle": 30.0})
    return stack


def _source() -> np.ndarray:
    """Return a small RGB source with a vertical luminance step."""
    image = np.zeros((32, 32, 3), dtype=np.float32)
    image[:, 16:] = 1.0
    return image


def _solid(height: int, width: int, rgb: tuple[int, int, int]) -> np.ndarray:
    image = np.zeros((height, width, 3), dtype=np.uint8)
    image[:, :] = rgb
    return image


# --- 1. EffectCard and EffectRows compositing controls -----------------------------


def test_card_compositing_controls_have_object_names_and_all_modes(rows: EffectRows) -> None:
    """Opacity slider and blend box exist with their object names and seven modes."""
    rows.load(_stack())
    QApplication.processEvents()
    card = rows.cards[0]
    assert isinstance(card, EffectCard)
    assert card.opacity_slider.objectName() == "effect_card_opacity"
    assert card.blend_box.objectName() == "effect_card_blend"
    assert [card.blend_box.itemData(i) for i in range(card.blend_box.count())] == list(
        BLEND_MODES
    )
    assert [card.blend_box.itemText(i) for i in range(card.blend_box.count())] == [
        BLEND_MODE_LABELS[mode] for mode in BLEND_MODES
    ]
    assert card.opacity_slider.value() == 100
    assert card.blend_box.currentData() == "normal"


def test_card_opacity_and_blend_emit_scaled_values(rows: EffectRows) -> None:
    """Opacity maps 0..100 to 0.0..1.0 and blend changes announce (index, value)."""
    opacities: list[tuple[int, float]] = []
    blends: list[tuple[int, str]] = []
    rows.opacity_changed.connect(lambda i, v: opacities.append((i, v)))
    rows.blend_mode_changed.connect(lambda i, m: blends.append((i, m)))
    rows.load(_stack())
    QApplication.processEvents()
    card = rows.cards[1]

    card.opacity_slider.box.setValue(0)
    card.opacity_slider.box.setValue(50)
    card.opacity_slider.box.setValue(100)
    card.blend_box.setCurrentIndex(card.blend_box.findData("multiply"))
    card.blend_box.setCurrentIndex(card.blend_box.findData("difference"))
    QApplication.processEvents()
    assert opacities == [(1, 0.0), (1, 0.5), (1, 1.0)]
    assert blends == [(1, "multiply"), (1, "difference")]


def test_load_syncs_compositing_silently_from_the_stack(rows: EffectRows) -> None:
    """Stack opacity and blend mode appear on the card without emitting changes."""
    stack = _stack()
    stack.set_opacity(0, 0.35)
    stack.set_blend_mode(0, "screen")
    stack.set_enabled(1, False)
    seen: list[tuple] = []
    rows.opacity_changed.connect(lambda i, v: seen.append(("opacity", i, v)))
    rows.blend_mode_changed.connect(lambda i, m: seen.append(("blend", i, m)))
    rows.load(stack)
    QApplication.processEvents()
    assert seen == []
    card = rows.cards[0]
    assert card.opacity_slider.value() == 35
    assert card.blend_box.currentData() == "screen"
    assert card.opacity_slider.isEnabled()
    assert card.blend_box.isEnabled()

    disabled = rows.cards[1]
    assert not disabled.opacity_slider.isEnabled()
    assert not disabled.blend_box.isEnabled()


def test_card_compositing_survives_set_compact_specs_rebuild(rows: EffectRows) -> None:
    """Rebuilding the details keeps the remembered opacity and blend mode silently."""
    rows.load(_stack())
    QApplication.processEvents()
    card = rows.cards[1]
    card.set_compositing(0.42, "overlay")
    seen: list[tuple] = []
    card.opacity_changed.connect(lambda v: seen.append(("opacity", v)))
    card.blend_mode_changed.connect(lambda m: seen.append(("blend", m)))
    specs = [spec for spec in card.specs if spec.id in ("brightness", "white")]
    card.set_compact_specs(specs)
    QApplication.processEvents()
    assert seen == []
    assert card.opacity_slider.value() == 42
    assert card.blend_box.currentData() == "overlay"
    assert card.opacity_slider.objectName() == "effect_card_opacity"
    assert card.blend_box.objectName() == "effect_card_blend"


# --- 2. MaskPanel procedural masks and controls ------------------------------------


def test_mask_panel_generates_edges_blocks_and_invert(panel: MaskPanel) -> None:
    """Edges, blocks and invert fill the active plane at 8-bit precision."""
    source = _source()
    panel.set_source(source)
    mask_id = panel.new_mask()
    assert mask_id is not None
    plane = panel.active_plane()
    assert plane is not None

    panel.generate("edges")
    expected_edges = quantize(mask_module.from_edges(source))
    assert np.array_equal(plane, expected_edges)
    assert plane.max() > 0.0

    panel.generate("blocks")
    expected_blocks = quantize(mask_module.from_blocks(plane.shape))
    assert np.array_equal(plane, expected_blocks)
    assert set(np.unique(plane)) <= {0.0, 1.0}

    previous = plane.copy()
    panel.generate("invert")
    assert np.array_equal(plane, quantize(1.0 - previous))


def test_mask_panel_edges_without_source_reports_failure(panel: MaskPanel) -> None:
    """From edges without a source emits failed(NO_SOURCE) and leaves the plane intact."""
    panel.set_source(_source())
    panel.new_mask()
    plane = panel.active_plane()
    assert plane is not None
    panel.generate("fill")
    before = plane.copy()
    failures: list[str] = []
    panel.failed.connect(failures.append)
    panel.set_source(None)
    panel.generate("edges")
    assert failures == [NO_SOURCE]
    assert np.array_equal(plane, before)


def test_mask_panel_feather_brush_and_canvas_toggle(panel: MaskPanel) -> None:
    """Feather, brush settings and the canvas paint toggle relay their signals."""
    assert panel.feather_spin.objectName() == "mask_feather"
    assert panel.feather_spin.minimum() == 0
    assert panel.feather_spin.maximum() == 100
    assert panel.feather_spin.suffix() == "%"
    assert panel.feather_spin.value() == 0
    assert panel.paint_on_canvas_button.objectName() == "mask_paint_on_canvas"
    assert panel.paint_on_canvas_button.isCheckable()
    assert panel.invert_button.objectName() == "mask_invert"
    assert panel.edges_button.objectName() == "mask_gen_edges"
    assert panel.blocks_button.objectName() == "mask_gen_blocks"

    brush_events: list[bool] = []
    toggles: list[bool] = []
    panel.brush_changed.connect(lambda: brush_events.append(True))
    panel.canvas_paint_toggled.connect(toggles.append)
    panel.tool_box.setCurrentIndex(panel.tool_box.findData(0.0))
    panel.radius_spin.setValue(17)
    panel.feather_spin.setValue(25)
    QApplication.processEvents()
    assert len(brush_events) >= 3
    assert panel.brush_settings() == (0.0, 17, 0.25)

    panel.paint_on_canvas_button.setChecked(True)
    panel.paint_on_canvas_button.setChecked(False)
    QApplication.processEvents()
    assert toggles == [True, False]


def test_mask_panel_set_active_plane_quantizes_and_emits(panel: MaskPanel) -> None:
    """set_active_plane quantizes into the active slot and emits mask_painted."""
    panel.set_source(_source())
    mask_id = panel.new_mask()
    assert mask_id is not None
    painted: list[str] = []
    panel.mask_painted.connect(painted.append)
    plane = np.full((32, 32), 0.1234, dtype=np.float32)
    panel.set_active_plane(plane, emit=True)
    stored = panel.active_plane()
    assert stored is not None
    assert np.array_equal(stored, quantize(plane))
    assert painted == [mask_id]
    panel.set_active_plane(np.zeros((32, 32), dtype=np.float32), emit=False)
    assert painted == [mask_id]


def test_mask_panel_size_hint_stays_compact(panel: MaskPanel) -> None:
    """The new controls keep the panel width hint at or under 340 pixels."""
    panel.set_source(_source())
    panel.new_mask()
    QApplication.processEvents()
    assert panel.sizeHint().width() <= 340


# --- 3. PreviewCanvas direct mask painting -----------------------------------------


def _send_scene_mouse(
    canvas: PreviewCanvas,
    kind: QEvent.Type,
    scene_x: float,
    scene_y: float,
    *,
    button: Qt.MouseButton = Qt.MouseButton.LeftButton,
    modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier,
) -> None:
    """Send a mouse event to the canvas viewport at a scene coordinate."""
    viewport_point = canvas.mapFromScene(QPointF(scene_x, scene_y))
    local = QPointF(viewport_point)
    event = QMouseEvent(
        kind,
        local,
        local,
        button,
        button,
        modifiers,
    )
    QApplication.sendEvent(canvas.viewport(), event)


def test_canvas_mask_paint_mode_toggle_and_overlay(canvas: PreviewCanvas) -> None:
    """Painting mode toggles, shows the scaled red overlay and hides it when off."""
    canvas.set_image(_solid(64, 64, (10, 10, 10)))
    canvas.set_zoom(1.0)
    QApplication.processEvents()
    plane = np.zeros((32, 32), dtype=np.float32)
    assert canvas.is_mask_paint_mode() is False
    assert canvas._mask_item.scene() is None

    canvas.set_mask_paint_mode(True, plane, radius=4, feather=0.0)
    assert canvas.is_mask_paint_mode() is True
    assert canvas._mask_item.zValue() == 10
    assert canvas._mask_item.scene() is canvas.scene()
    assert canvas._mask_item.isVisible()
    assert canvas._mask_item.sceneBoundingRect() == canvas._item.sceneBoundingRect()

    canvas.set_mask_paint_mode(False)
    assert canvas.is_mask_paint_mode() is False
    assert canvas._mask_item.scene() is None


def test_canvas_paints_brush_and_emits_signals(canvas: PreviewCanvas) -> None:
    """A left click paints a hard disc, emits updated and finishes quantized."""
    canvas.set_image(_solid(64, 64, (10, 10, 10)))
    canvas.set_zoom(1.0)
    QApplication.processEvents()
    plane = np.zeros((64, 64), dtype=np.float32)
    updates: list[np.ndarray] = []
    finished: list[np.ndarray] = []
    canvas.mask_stroke_updated.connect(updates.append)
    canvas.mask_stroke_finished.connect(finished.append)
    canvas.set_mask_paint_mode(True, plane, brush_value=1.0, radius=4, feather=0.0)

    _send_scene_mouse(canvas, QEvent.Type.MouseButtonPress, 20.0, 20.0)
    _send_scene_mouse(canvas, QEvent.Type.MouseButtonRelease, 20.0, 20.0)
    QApplication.processEvents()
    assert np.all(plane == 0.0)
    assert updates and updates[-1].dtype == np.float32
    assert updates[-1][20, 20] == pytest.approx(1.0)
    assert updates[-1][0, 0] == 0.0
    assert len(finished) == 1
    result = finished[0]
    assert result.shape == (64, 64) and result.dtype == np.float32
    assert np.allclose(result * 255.0, np.round(result * 255.0))
    assert result[20, 20] == pytest.approx(1.0)


def test_canvas_eraser_paints_zero(canvas: PreviewCanvas) -> None:
    """Brush value 0 erases the painted area back to zero."""
    canvas.set_image(_solid(64, 64, (10, 10, 10)))
    canvas.set_zoom(1.0)
    QApplication.processEvents()
    plane = np.ones((64, 64), dtype=np.float32)
    finished: list[np.ndarray] = []
    canvas.mask_stroke_finished.connect(finished.append)
    canvas.set_mask_paint_mode(True, plane, brush_value=0.0, radius=4, feather=0.0)
    _send_scene_mouse(canvas, QEvent.Type.MouseButtonPress, 32.0, 32.0)
    _send_scene_mouse(canvas, QEvent.Type.MouseButtonRelease, 32.0, 32.0)
    QApplication.processEvents()
    assert finished[0][32, 32] == 0.0
    assert finished[0][0, 0] == 1.0
    assert plane[32, 32] == 1.0


def test_canvas_feather_produces_soft_intermediate_values(canvas: PreviewCanvas) -> None:
    """A feathered brush creates a smooth ring of intermediate mask values."""
    canvas.set_image(_solid(64, 64, (10, 10, 10)))
    canvas.set_zoom(1.0)
    QApplication.processEvents()
    plane = np.zeros((64, 64), dtype=np.float32)
    finished: list[np.ndarray] = []
    canvas.mask_stroke_finished.connect(finished.append)
    canvas.set_mask_paint_mode(True, plane, brush_value=1.0, radius=10, feather=0.5)
    _send_scene_mouse(canvas, QEvent.Type.MouseButtonPress, 32.0, 32.0)
    _send_scene_mouse(canvas, QEvent.Type.MouseButtonRelease, 32.0, 32.0)
    QApplication.processEvents()
    result = finished[0]
    assert result[32, 32] > 0.9
    assert np.any((result > 0.0) & (result < 1.0))
    assert result[0, 0] == 0.0


def test_canvas_segment_interpolation_leaves_no_gap(canvas: PreviewCanvas) -> None:
    """A fast drag stamps evenly along the segment with no hole in between."""
    canvas.set_image(_solid(64, 64, (10, 10, 10)))
    canvas.set_zoom(1.0)
    QApplication.processEvents()
    plane = np.zeros((64, 64), dtype=np.float32)
    finished: list[np.ndarray] = []
    canvas.mask_stroke_finished.connect(finished.append)
    canvas.set_mask_paint_mode(True, plane, brush_value=1.0, radius=3, feather=0.0)
    _send_scene_mouse(canvas, QEvent.Type.MouseButtonPress, 10.0, 32.0)
    _send_scene_mouse(canvas, QEvent.Type.MouseMove, 54.0, 32.0)
    _send_scene_mouse(canvas, QEvent.Type.MouseButtonRelease, 54.0, 32.0)
    QApplication.processEvents()
    result = finished[0]
    row = result[32, 10:55]
    assert np.all(row > 0.9)
    assert result[32, 54] == pytest.approx(1.0)


def test_canvas_paint_mode_off_never_edits_mask_and_pans_normally(
    canvas: PreviewCanvas,
) -> None:
    """With paint mode off, a left drag pans and leaves the mask plane untouched."""
    canvas.set_image(_solid(100, 100, (255, 255, 255)))
    canvas.set_zoom(4.0)
    QApplication.processEvents()
    plane = np.zeros((100, 100), dtype=np.float32)
    canvas.set_mask_paint_mode(True, plane, radius=5)
    canvas.set_mask_paint_mode(False)
    finished: list[np.ndarray] = []
    canvas.mask_stroke_finished.connect(finished.append)

    horizontal = canvas.horizontalScrollBar()
    horizontal.setValue(horizontal.maximum() // 2)
    before = horizontal.value()
    viewport_point = QPointF(100.0, 100.0)
    left = Qt.MouseButton.LeftButton
    for kind, x in (
        (QEvent.Type.MouseButtonPress, 100.0),
        (QEvent.Type.MouseMove, 60.0),
        (QEvent.Type.MouseButtonRelease, 60.0),
    ):
        event = QMouseEvent(
            kind,
            QPointF(x, viewport_point.y()),
            QPointF(x, viewport_point.y()),
            left,
            left,
            Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(canvas.viewport(), event)
    QApplication.processEvents()
    assert horizontal.value() == before + 40
    assert finished == []
    assert not np.any(plane)
    assert canvas._mask_plane is not None and not np.any(canvas._mask_plane)
    assert canvas._mask_plane is not None and not np.any(canvas._mask_plane)
    assert finished == []


def test_canvas_alt_left_pans_in_paint_mode(canvas: PreviewCanvas) -> None:
    """Alt plus left drag pans the canvas even while paint mode is active."""
    canvas.set_image(_solid(100, 100, (255, 255, 255)))
    canvas.set_zoom(4.0)
    QApplication.processEvents()
    plane = np.zeros((100, 100), dtype=np.float32)
    canvas.set_mask_paint_mode(True, plane, radius=5)
    finished: list[np.ndarray] = []
    canvas.mask_stroke_finished.connect(finished.append)
    horizontal = canvas.horizontalScrollBar()
    horizontal.setValue(horizontal.maximum() // 2)
    before = horizontal.value()
    alt = Qt.KeyboardModifier.AltModifier
    left = Qt.MouseButton.LeftButton
    press = QMouseEvent(
        QEvent.Type.MouseButtonPress,
        QPointF(100.0, 100.0),
        QPointF(100.0, 100.0),
        left,
        left,
        alt,
    )
    move = QMouseEvent(
        QEvent.Type.MouseMove,
        QPointF(60.0, 100.0),
        QPointF(60.0, 100.0),
        left,
        left,
        alt,
    )
    release = QMouseEvent(
        QEvent.Type.MouseButtonRelease,
        QPointF(60.0, 100.0),
        QPointF(60.0, 100.0),
        left,
        left,
        alt,
    )
    QApplication.sendEvent(canvas.viewport(), press)
    QApplication.sendEvent(canvas.viewport(), move)
    QApplication.sendEvent(canvas.viewport(), release)
    QApplication.processEvents()
    assert horizontal.value() == before + 40
    assert not np.any(plane)


def test_canvas_set_mask_overlay_plane_copies_read_only_array(canvas: PreviewCanvas) -> None:
    """A read-only plane is copied so painting works and leaves the original untouched."""
    canvas.set_image(_solid(64, 64, (10, 10, 10)))
    canvas.set_zoom(1.0)
    QApplication.processEvents()
    plane = np.zeros((64, 64), dtype=np.float32)
    plane.flags.writeable = False
    finished: list[np.ndarray] = []
    canvas.mask_stroke_finished.connect(finished.append)
    canvas.set_mask_overlay_plane(plane)
    canvas.set_mask_paint_mode(True, brush_value=1.0, radius=4, feather=0.0)
    _send_scene_mouse(canvas, QEvent.Type.MouseButtonPress, 20.0, 20.0)
    _send_scene_mouse(canvas, QEvent.Type.MouseButtonRelease, 20.0, 20.0)
    QApplication.processEvents()
    assert not plane.flags.writeable
    assert not np.any(plane)
    assert len(finished) == 1
    assert finished[0][20, 20] == pytest.approx(1.0)


def test_canvas_set_mask_paint_mode_keeps_brush_settings(canvas: PreviewCanvas) -> None:
    """Enabling paint mode without brush arguments keeps the previous brush settings."""
    canvas.set_mask_brush(radius=42)
    canvas.set_mask_paint_mode(True)
    assert canvas._mask_brush_radius == 42


def test_canvas_click_outside_image_starts_no_stroke(canvas: PreviewCanvas) -> None:
    """A click outside the image starts neither a stroke nor an update signal."""
    canvas.set_image(_solid(64, 64, (10, 10, 10)))
    canvas.set_zoom(1.0)
    QApplication.processEvents()
    plane = np.zeros((64, 64), dtype=np.float32)
    updates: list[np.ndarray] = []
    finished: list[np.ndarray] = []
    canvas.mask_stroke_updated.connect(updates.append)
    canvas.mask_stroke_finished.connect(finished.append)
    canvas.set_mask_paint_mode(True, plane, radius=4, feather=0.0)
    _send_scene_mouse(canvas, QEvent.Type.MouseButtonPress, 70.0, 32.0)
    _send_scene_mouse(canvas, QEvent.Type.MouseButtonRelease, 70.0, 32.0)
    QApplication.processEvents()
    assert updates == []
    assert finished == []
    assert not canvas._mask_stroking
    assert canvas._mask_plane is not None and not np.any(canvas._mask_plane)


def test_canvas_leave_event_clears_brush_hover(canvas: PreviewCanvas) -> None:
    """Leaving the canvas or its viewport forgets the hovered brush position."""
    canvas.set_image(_solid(64, 64, (10, 10, 10)))
    canvas.set_zoom(1.0)
    QApplication.processEvents()
    plane = np.zeros((64, 64), dtype=np.float32)
    canvas.set_mask_paint_mode(True, plane, radius=4)
    _send_scene_mouse(canvas, QEvent.Type.MouseMove, 32.0, 32.0)
    assert canvas._mask_cursor_scene is not None
    QApplication.sendEvent(canvas, QEvent(QEvent.Type.Leave))
    assert canvas._mask_cursor_scene is None
    _send_scene_mouse(canvas, QEvent.Type.MouseMove, 32.0, 32.0)
    assert canvas._mask_cursor_scene is not None
    QApplication.sendEvent(canvas.viewport(), QEvent(QEvent.Type.Leave))
    assert canvas._mask_cursor_scene is None
