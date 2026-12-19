"""Integration tests for P1.6C: Studio wiring of P1 dialogs, compositing, masks and ANSI."""

from __future__ import annotations

import os
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np  # noqa: E402
import pytest  # noqa: E402
from PySide6.QtCore import QEvent, QPointF, QSettings, Qt  # noqa: E402
from PySide6.QtGui import QMouseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

import lattice.dither  # noqa: E402,F401
import lattice.effects  # noqa: E402,F401
import lattice.renderers  # noqa: E402,F401
from lattice import window as window_module  # noqa: E402
from lattice.window import MainWindow  # noqa: E402


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    """Return the shared offscreen QApplication."""
    app = QApplication.instance()
    return app if isinstance(app, QApplication) else QApplication([])


@pytest.fixture
def window(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> MainWindow:
    """Build an isolated studio window with a temporary QSettings home."""
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: None)
    config_dir = tmp_path / "xdg_config"
    config_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_dir))
    QSettings.setPath(QSettings.Format.NativeFormat, QSettings.Scope.UserScope, str(config_dir))
    built = MainWindow()
    built.show()
    QApplication.processEvents()
    try:
        yield built
    finally:
        built.shutdown()
        built.close()
        built.deleteLater()
        QApplication.processEvents()


def _gradient(height: int = 32, width: int = 32) -> np.ndarray:
    """Return a deterministic float32 RGB gradient in [0, 1]."""
    ys, xs = np.mgrid[0:height, 0:width].astype(np.float32)
    u = xs / max(1, width - 1)
    v = ys / max(1, height - 1)
    return np.ascontiguousarray(
        np.stack([0.1 + 0.8 * u, 0.1 + 0.8 * v, 0.9 - 0.7 * u * v], axis=2),
        dtype=np.float32,
    )


def _pump(condition, timeout: float = 5.0) -> bool:
    """Process Qt events until condition() is true or the timeout expires."""
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.005)
    QApplication.processEvents()
    return bool(condition())


def _send_scene_mouse(
    canvas,
    kind: QEvent.Type,
    scene_x: float,
    scene_y: float,
) -> None:
    """Send a left mouse event to the canvas viewport at a scene coordinate."""
    viewport_point = canvas.mapFromScene(QPointF(scene_x, scene_y))
    local = QPointF(viewport_point)
    event = QMouseEvent(
        kind,
        local,
        local,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    QApplication.sendEvent(canvas.viewport(), event)


# --- 1. New from text ---------------------------------------------------------------


def test_new_from_text_adopts_rgba_source(
    window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """new_from_text loads the returned RGBA image, keeping alpha and updating the UI."""
    rgba = np.zeros((24, 32, 4), dtype=np.float32)
    rgba[..., 0] = 0.8
    rgba[..., 1] = 0.2
    rgba[..., 2] = 0.4
    rgba[..., 3] = 1.0
    rgba[0, 0, 3] = 0.0
    seen: list[object] = []

    def fake_ask(parent=None):
        seen.append(parent)
        return rgba.copy()

    monkeypatch.setattr(window_module, "ask_text_source", fake_ask)

    assert window.actions["new_from_text"].text() == "New from text…"
    assert window.new_from_text() is True
    assert seen == [window]
    assert window.source is not None and window.source.shape == (24, 32, 4)
    assert window.prepared_source is not None
    assert window.prepared_source.shape == (24, 32, 4)
    assert np.allclose(window.prepared_source[..., 3], rgba[..., 3])
    assert window.stack.currentWidget() is window.canvas
    assert window.canvas._before is not None
    assert window.mask_panel._source is not None
    assert window.mask_panel._source.shape == (24, 32, 4)


def test_new_from_text_cancel_keeps_the_document(
    window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancelled Text as source dialog leaves the current source untouched."""
    source = _gradient(16, 16)
    assert window.set_source(source) is True
    monkeypatch.setattr(window_module, "ask_text_source", lambda parent=None: None)
    assert window.new_from_text() is False
    assert window.source is not None
    assert np.allclose(window.source, source)


# --- 2. Batch process ---------------------------------------------------------------


def test_batch_process_action_opens_dialog_with_current_spec(
    window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The File action opens BatchDialog with a deep copy of the synced Studio spec."""
    captured: dict[str, object] = {}

    class FakeBatchDialog:
        def __init__(self, spec, *, context=None, parent=None) -> None:
            captured["spec"] = spec
            captured["context"] = context
            captured["parent"] = parent

        def exec(self) -> int:
            captured["exec"] = True
            return 0

    monkeypatch.setattr(window_module, "BatchDialog", FakeBatchDialog)
    window._add_effect("noise")
    window.effect_stack.set_opacity(0, 0.5)

    keys = [action.objectName() for action in window.file_menu.actions()]
    assert "batch_process" in keys
    assert window.actions["batch_process"].text() == "Batch process…"
    assert keys.index("batch_process") == keys.index("export_text") + 1

    window.actions["batch_process"].trigger()
    QApplication.processEvents()

    assert captured.get("exec") is True
    assert captured["parent"] is window
    spec = captured["spec"]
    assert len(spec.post_effects) == 1
    assert spec.post_effects[0].effect_id == "noise"
    assert spec.post_effects[0].opacity == pytest.approx(0.5)
    context = captured["context"]
    assert context.mask_ids == window.render_context().mask_ids
    assert context.seed == window.spec.seed


# --- 3. Effect rows opacity and blend mode -----------------------------------------


def test_effect_rows_opacity_and_blend_update_spec_and_undo_redo(
    window: MainWindow,
) -> None:
    """Card opacity and blend edits land on the stack and spec, and undo/redo round-trip."""
    window.set_source(_gradient(24, 24))
    window._add_effect("noise")
    QApplication.processEvents()

    card = window.effect_rows.cards[0]
    card.opacity_slider.box.setValue(40)
    QApplication.processEvents()
    assert window.effect_stack.live_slots()[0].instance.opacity == pytest.approx(0.4)
    assert window.spec.post_effects[0].opacity == pytest.approx(0.4)

    card = window.effect_rows.cards[0]
    card.blend_box.setCurrentIndex(card.blend_box.findData("screen"))
    QApplication.processEvents()
    assert window.effect_stack.live_slots()[0].instance.blend_mode == "screen"
    assert window.spec.post_effects[0].blend_mode == "screen"

    assert window.undo() is True
    assert window.effect_stack.live_slots()[0].instance.blend_mode == "normal"
    assert window.effect_stack.live_slots()[0].instance.opacity == pytest.approx(0.4)
    assert window.spec.post_effects[0].blend_mode == "normal"
    assert window.spec.post_effects[0].opacity == pytest.approx(0.4)

    assert window.undo() is True
    assert window.effect_stack.live_slots()[0].instance.opacity == pytest.approx(1.0)
    assert window.spec.post_effects[0].opacity == pytest.approx(1.0)

    assert window.redo() is True
    assert window.effect_stack.live_slots()[0].instance.opacity == pytest.approx(0.4)
    assert window.redo() is True
    assert window.effect_stack.live_slots()[0].instance.blend_mode == "screen"


def test_disabling_a_card_updates_its_compositing_controls(window: MainWindow) -> None:
    """Toggling the card switch off disables opacity and blend on the card."""
    window._add_effect("noise")
    QApplication.processEvents()
    card = window.effect_rows.cards[0]
    card.switch.setChecked(False)
    QApplication.processEvents()
    assert window.effect_stack.live_slots()[0].instance.enabled is False
    card = window.effect_rows.cards[0]
    assert not card.opacity_slider.isEnabled()
    assert not card.blend_box.isEnabled()


# --- 4. Direct mask painting on the canvas -----------------------------------------


def test_canvas_mask_paint_toggle_creates_mask_and_commits_stroke(window: MainWindow) -> None:
    """Enabling paint creates a mask, a canvas stroke reaches the panel and context."""
    window.set_source(_gradient(32, 32))
    assert _pump(lambda: window.canvas._after is not None)
    assert window.mask_panel.mask_ids() == []

    button = window.mask_panel.paint_on_canvas_button
    button.setChecked(True)
    QApplication.processEvents()

    assert window.mask_panel.mask_ids() == ["mask_1"]
    assert window.canvas.is_mask_paint_mode() is True
    plane = window.mask_panel.active_plane()
    assert plane is not None
    assert plane.shape == (32, 32)
    assert float(plane.max()) == 0.0

    window.mask_panel.radius_spin.setValue(3)
    window.mask_panel.feather_spin.setValue(50)
    QApplication.processEvents()
    assert window.canvas._mask_brush_radius == 3
    assert window.canvas._mask_brush_feather == pytest.approx(0.5)

    window.canvas.set_zoom(1.0)
    QApplication.processEvents()
    _send_scene_mouse(window.canvas, QEvent.Type.MouseButtonPress, 16.0, 16.0)
    _send_scene_mouse(window.canvas, QEvent.Type.MouseButtonRelease, 16.0, 16.0)
    QApplication.processEvents()

    updated = window.mask_panel.active_plane()
    assert updated is not None
    assert updated[16, 16] == pytest.approx(1.0)
    assert float(updated.max()) == pytest.approx(1.0)
    context = window.render_context()
    assert "mask_1" in context.masks
    assert np.array_equal(context.masks["mask_1"], updated)

    button.setChecked(False)
    QApplication.processEvents()
    assert window.canvas.is_mask_paint_mode() is False


def test_canvas_mask_paint_refuses_without_a_source(window: MainWindow) -> None:
    """Enabling paint with no image unchecks the button and reports the reason."""
    button = window.mask_panel.paint_on_canvas_button
    button.setChecked(True)
    QApplication.processEvents()
    assert button.isChecked() is False
    assert window.canvas.is_mask_paint_mode() is False
    assert window.mask_panel.mask_ids() == []
    assert "Load an image before creating or generating a mask." in (
        window.statusBar().currentMessage()
    )


def test_deleting_the_active_mask_leaves_canvas_paint_mode(window: MainWindow) -> None:
    """Deleting the last mask turns canvas painting off and unchecks the button."""
    window.set_source(_gradient(24, 24))
    window.mask_panel.paint_on_canvas_button.setChecked(True)
    QApplication.processEvents()
    assert window.canvas.is_mask_paint_mode() is True

    window.mask_panel.delete_active()
    QApplication.processEvents()
    assert window.canvas.is_mask_paint_mode() is False
    assert window.mask_panel.paint_on_canvas_button.isChecked() is False


# --- 5. ANSI 16 and ANSI 256 text export -------------------------------------------


def test_export_text_writes_ansi16_and_ansi256_files(
    window: MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The text export filter selects ANSI modes and writes real coloured .ansi files."""
    window.set_source(_gradient(32, 32))
    window.show_mode("glyph")
    window.spec.pixel_size = 8
    window._sync_all()

    out16 = tmp_path / "out16.ansi"
    monkeypatch.setattr(
        window_module.QFileDialog,
        "getSaveFileName",
        lambda *args, **kwargs: (str(out16), "ANSI 16 colours (*.ansi)"),
    )
    window.export_text()
    assert out16.is_file()
    text16 = out16.read_text(encoding="utf-8")
    assert "\x1b[" in text16 and "\x1b[0m" in text16
    assert "48;5;" not in text16 and "48;2;" not in text16
    assert "\x1b[3" in text16 or "\x1b[4" in text16
    assert "\x1b[9" in text16 or "\x1b[10" in text16 or "\x1b[4" in text16

    out256 = tmp_path / "out256.ansi"
    monkeypatch.setattr(
        window_module.QFileDialog,
        "getSaveFileName",
        lambda *args, **kwargs: (str(out256), "ANSI 256 colours (*.ansi)"),
    )
    window.export_text()
    assert out256.is_file()
    text256 = out256.read_text(encoding="utf-8")
    assert "\x1b[0m" in text256
    assert "48;5;" in text256 or "38;5;" in text256
    assert "48;2;" not in text256 and "38;2;" not in text256

    out_explicit = tmp_path / "out_explicit.ansi"
    monkeypatch.setattr(
        window_module.QFileDialog,
        "getSaveFileName",
        lambda *args, **kwargs: (str(out_explicit), "All files (*)"),
    )
    window.export_text(fmt="ansi256")
    explicit_text = out_explicit.read_text(encoding="utf-8")
    assert explicit_text == text256


def test_export_text_handles_extensionless_and_bad_suffix(
    window: MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Extensionless paths use the selected filter; invalid suffixes report cleanly."""
    window.set_source(_gradient(32, 32))
    window.show_mode("glyph")
    window.spec.pixel_size = 8
    window._sync_all()

    base_html = tmp_path / "no_ext_html"
    monkeypatch.setattr(
        window_module.QFileDialog,
        "getSaveFileName",
        lambda *args, **kwargs: (str(base_html), "HTML (*.html)"),
    )
    window.export_text()
    assert (tmp_path / "no_ext_html.html").is_file()

    explicit_html = tmp_path / "explicit.html"
    monkeypatch.setattr(
        window_module.QFileDialog,
        "getSaveFileName",
        lambda *args, **kwargs: (str(explicit_html), "ANSI 16 colours (*.ansi)"),
    )
    window.export_text()
    assert "<html" in explicit_html.read_text(encoding="utf-8").lower()

    reported: list[str] = []
    monkeypatch.setattr(window, "report", reported.append)
    bad = tmp_path / "bad.jpg"
    monkeypatch.setattr(
        window_module.QFileDialog,
        "getSaveFileName",
        lambda *args, **kwargs: (str(bad), "All files (*)"),
    )
    window.export_text()
    assert reported


def test_switching_active_mask_during_canvas_paint_updates_overlay(
    window: MainWindow,
) -> None:
    """Selecting another mask in the list refreshes the canvas plane before painting."""
    window.set_source(_gradient(24, 24))
    assert _pump(lambda: window.canvas._after is not None)
    window.mask_panel.new_mask("mask_a")
    window.mask_panel.generate("fill")
    window.mask_panel.new_mask("mask_b")
    window.mask_panel.generate("clear")
    window.mask_panel.list.setCurrentRow(0)  # mask_a (all 1.0)
    QApplication.processEvents()

    window.mask_panel.paint_on_canvas_button.setChecked(True)
    QApplication.processEvents()
    assert window.canvas._mask_plane is not None
    assert float(window.canvas._mask_plane.mean()) == pytest.approx(1.0)

    window.mask_panel.list.setCurrentRow(1)  # switch to mask_b (all 0.0)
    QApplication.processEvents()
    assert window.canvas._mask_plane is not None
    assert float(window.canvas._mask_plane.mean()) == pytest.approx(0.0)


def test_new_from_text_and_batch_respect_baking_guard(
    window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither dialog opens while a bake is in flight."""
    called: list[str] = []
    monkeypatch.setattr(
        window_module,
        "ask_text_source",
        lambda _parent: called.append("text") or None,
    )
    monkeypatch.setattr(
        window_module,
        "BatchDialog",
        lambda *args, **kwargs: called.append("batch"),
    )
    window._baking = True
    try:
        assert window.new_from_text() is False
        window.open_batch_dialog()
    finally:
        window._baking = False
    assert called == []
