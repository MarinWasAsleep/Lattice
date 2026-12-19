"""Tests for Lot P0.3: clipboard, drag-out, share codes and built-in samples in the studio."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import copy
from pathlib import Path

import numpy as np
import pytest
from PIL import Image as PILImage
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QImage, QKeySequence, QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit, QMessageBox

import lattice.dither  # noqa: F401
import lattice.effects  # noqa: F401
import lattice.renderers  # noqa: F401
from lattice.i18n import tr
from lattice.modes.glyph.document import grid_bundle
from lattice.preset import to_json
from lattice.share_code import decode_preset_code, encode_preset_code
from lattice.textout import render_text
from lattice.ui.canvas import PreviewCanvas
from lattice.ui.empty import EmptyState
from lattice.window import MainWindow


class FakeSettings:
    """In-memory QSettings stand-in so no test touches the real user configuration."""

    store: dict[str, object] = {}

    def __init__(self, organisation: str, application: str) -> None:
        self._prefix = f"{organisation}/{application}/"

    def value(self, key: str, default: object = None, type: object = None) -> object:
        """Return the stored value of key, or default, matching QSettings.value."""
        return FakeSettings.store.get(self._prefix + key, default)

    def setValue(self, key: str, value: object) -> None:
        """Store value under key."""
        FakeSettings.store[self._prefix + key] = value


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    """Return the shared offscreen QApplication."""
    app = QApplication.instance()
    return app if isinstance(app, QApplication) else QApplication([])


@pytest.fixture
def window(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> MainWindow:
    """Build an isolated studio window with dialogs stubbed and clipboard cleared."""
    FakeSettings.store = {}
    monkeypatch.setattr("lattice.window.QSettings", FakeSettings)
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: None)
    clipboard = QApplication.clipboard()
    clipboard.clear()
    built = MainWindow()
    built._settings = FakeSettings("Lattice", "Lattice")
    built.show()
    QApplication.processEvents()
    try:
        yield built
    finally:
        clipboard.clear()
        built.shutdown()
        built.close()
        built.deleteLater()
        QApplication.processEvents()


def _gradient(height: int = 32, width: int = 40) -> np.ndarray:
    """Return a deterministic float32 RGB gradient in [0, 1]."""
    ys, xs = np.mgrid[0:height, 0:width].astype(np.float32)
    u = xs / max(1, width - 1)
    v = ys / max(1, height - 1)
    return np.ascontiguousarray(
        np.stack([0.1 + 0.8 * u, 0.1 + 0.8 * v, 0.9 - 0.7 * u * v], axis=2),
        dtype=np.float32,
    )


def _solid(height: int, width: int, rgb: tuple[int, int, int]) -> np.ndarray:
    """Return a uint8 RGB array filled with one colour."""
    image = np.zeros((height, width, 3), dtype=np.uint8)
    image[:, :] = rgb
    return image


def _qimage(array: np.ndarray) -> QImage:
    """Wrap a uint8 RGB or RGBA array in a private QImage of the matching format."""
    data = np.ascontiguousarray(array, dtype=np.uint8)
    height, width, channels = data.shape
    fmt = (
        QImage.Format.Format_RGBA8888
        if channels == 4
        else QImage.Format.Format_RGB888
    )
    return QImage(data.data, width, height, width * channels, fmt).copy()


def _mouse(
    kind: QEvent.Type,
    x: float,
    y: float,
    button: Qt.MouseButton,
    buttons: Qt.MouseButton,
    modifiers: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier,
) -> QMouseEvent:
    """Build a mouse event at a viewport position with explicit buttons and modifiers."""
    point = QPointF(x, y)
    return QMouseEvent(kind, point, point, button, buttons, modifiers)


# --- Empty state and samples -------------------------------------------------------


def test_empty_state_stays_backwards_compatible_and_offers_samples(
    qapp: QApplication,
) -> None:
    """EmptyState(text) still works; set_samples adds a discreet row under the message."""
    state = EmptyState("Drop an image here.")
    try:
        assert state.message() == "Drop an image here."
        state.set_message("Open an image to start.")
        assert state.message() == "Open an image to start."
        seen: list[str] = []
        state.set_samples(
            [("studio_sphere", "Studio Sphere"), ("chromatic_prism", "Chromatic Prism")],
            seen.append,
        )
        state.show()
        QApplication.processEvents()
        assert state.samples_label.text() == tr("Try a sample:")
        assert [button.text() for button in state.sample_buttons] == [
            "Studio Sphere",
            "Chromatic Prism",
        ]
        assert state._samples_container.isVisible()
        state.sample_buttons[1].click()
        assert seen == ["chromatic_prism"]
        state.set_samples([], seen.append)
        assert state.sample_buttons == []
        assert not state._samples_container.isVisible()
    finally:
        state.close()


def test_window_wires_empty_state_buttons_and_open_sample_menu(window: MainWindow) -> None:
    """The EmptyState row and the File > Open sample submenu both open a sample."""
    assert list(window.sample_actions) == [
        "studio_sphere",
        "chromatic_prism",
        "cutout_emblem",
    ]
    assert window.sample_menu.title() == tr("Open sample")
    assert any(action.menu() is window.sample_menu for action in window.file_menu.actions())
    assert len(window.empty.sample_buttons) == 3
    assert window.stack.currentWidget() is window.empty

    window.empty.sample_buttons[0].click()
    QApplication.processEvents()
    assert window.source is not None
    assert window.source.shape == (512, 512, 3)
    assert window.source.dtype == np.float32
    assert window.stack.currentWidget() is window.canvas
    assert window.statusBar().currentMessage() == tr(
        "Opened sample {name}", name=tr("Studio Sphere")
    )

    window.sample_actions["cutout_emblem"].trigger()
    QApplication.processEvents()
    assert window.source is not None
    assert window.source.shape == (512, 512, 4)
    assert float(window.source[0, 0, 3]) == 0.0
    assert float(window.source[256, 256, 3]) == 1.0
    assert window.statusBar().currentMessage() == tr(
        "Opened sample {name}", name=tr("Cutout Emblem (RGBA)")
    )


# --- Share code actions ------------------------------------------------------------


def test_copy_and_paste_look_code_actions_restore_the_mode_and_spec(window: MainWindow) -> None:
    """Copy look code writes one line; Paste look code adopts it back into the document."""
    window.set_source(_gradient())
    window.show_mode("dither")
    window._set_algorithm("bayer_4")
    window.set_seed(123)
    window._sync_spec_stack()
    expected = to_json(window._current_preset())

    window.actions["copy_look_code"].trigger()
    QApplication.processEvents()
    code = QApplication.clipboard().text()
    assert code.startswith("lattice1:")
    assert "\n" not in code
    assert to_json(decode_preset_code(code)) == expected
    assert window.statusBar().currentMessage() == tr("Copied look code to clipboard.")

    window.show_mode("glyph")
    assert window.current_mode() == "glyph"
    window.actions["paste_look_code"].trigger()
    QApplication.processEvents()
    assert window.current_mode() == "dither"
    assert window.spec.algorithm_id == "bayer_4"
    assert window.spec.seed == 123
    assert to_json(window._current_preset()) == expected
    assert window.statusBar().currentMessage() == tr("Pasted look code.")


def test_paste_look_code_reports_invalid_clipboard_without_crashing(
    window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plain text and a corrupt lattice1 code are refused cleanly."""
    reports: list[str] = []
    monkeypatch.setattr(window, "report", reports.append)
    clipboard = QApplication.clipboard()
    clipboard.setText("just some notes")
    assert window.paste_look_code() is False
    assert window.statusBar().currentMessage() == tr("No look code in clipboard.")
    assert reports == []

    clipboard.setText("lattice1:@@@")
    assert window.paste_look_code() is False
    assert len(reports) == 1
    assert "Cannot paste look code" in reports[0]


def test_paste_look_code_clears_the_previous_active_look(window: MainWindow) -> None:
    """Pasting a different look code forgets the curated look and refreshes the indicator."""
    window.set_source(_gradient())
    entry = next(
        item for item in window.looks_drawer.entries() if item.id == "pocket_green"
    )
    window._apply_look_entry(entry)
    assert window._active_look_id == entry.id
    window.show_mode("dither")
    window._set_algorithm("bayer_8")
    window.set_seed(999)
    window._sync_spec_stack()
    window.indicator.set_preset("Stale look")
    code = encode_preset_code(window._current_preset())
    expected_name = decode_preset_code(code).meta.get("name") or None
    clipboard = QApplication.clipboard()
    clipboard.setText(code)

    assert window.paste_look_code() is True
    assert window._active_look_id is None
    assert window.active_look_label.text() == tr("Custom look")
    assert window.indicator.preset_name() == expected_name
    assert window.indicator.preset_name() != "Stale look"


def test_look_code_actions_sit_under_load_and_save_preset(window: MainWindow) -> None:
    """File menu offers Copy/Paste look code right after Load/Save preset."""
    labels = [
        action.text()
        for action in window.file_menu.actions()
        if not action.isSeparator()
    ]
    save = labels.index(tr("Save preset"))
    assert labels[save + 1 : save + 3] == [
        tr("Copy look code"),
        tr("Paste look code"),
    ]


# --- Clipboard image and render ----------------------------------------------------


def test_paste_image_preserves_alpha_and_drops_opaque_format(window: MainWindow) -> None:
    """An RGBA clipboard image stays RGBA; an opaque one becomes RGB."""
    clipboard = QApplication.clipboard()
    rgba = np.zeros((6, 8, 4), dtype=np.uint8)
    rgba[:, :, 0] = 200
    rgba[:, :, 1] = 40
    rgba[:, :, 2] = 10
    rgba[2:5, 2:6, 3] = 255
    clipboard.setImage(_qimage(rgba))

    assert window.paste_image() is True
    assert window.source is not None
    assert window.source.shape == (6, 8, 4)
    assert window.source.dtype == np.float32
    assert float(window.source[0, 0, 3]) == 0.0
    assert float(window.source[3, 3, 3]) == 1.0
    assert float(window.source[3, 3, 0]) == pytest.approx(200 / 255, abs=1e-4)
    assert window.statusBar().currentMessage() == tr("Pasted image from clipboard.")

    rgb = np.zeros((5, 7, 3), dtype=np.uint8)
    rgb[:, :] = (12, 180, 240)
    clipboard.setImage(_qimage(rgb))
    assert window.paste_image() is True
    assert window.source is not None
    assert window.source.shape == (5, 7, 3)
    assert float(window.source[0, 0, 2]) == pytest.approx(240 / 255, abs=1e-4)


def test_paste_image_falls_back_to_a_look_code_then_reports_no_image(window: MainWindow) -> None:
    """Ctrl+V pastes a look code when no image is present, and says so otherwise."""
    window.set_source(_gradient())
    window.show_mode("dither")
    window._set_algorithm("bayer_8")
    code = encode_preset_code(window._current_preset())
    clipboard = QApplication.clipboard()
    clipboard.clear()
    clipboard.setText(code)
    window.show_mode("glyph")

    assert window.paste_image() is True
    assert window.current_mode() == "dither"
    assert window.spec.algorithm_id == "bayer_8"

    clipboard.clear()
    clipboard.setText("plain words")
    assert window.paste_image() is False
    assert window.statusBar().currentMessage() == tr("No image in clipboard.")


def test_ctrl_v_and_ctrl_c_stay_native_in_a_text_field(window: MainWindow) -> None:
    """A focused QLineEdit keeps its own paste and copy; the window actions never steal them."""
    assert window.actions["paste_image"].shortcut() == QKeySequence("Ctrl+V")
    assert window.actions["copy_render"].shortcut() == QKeySequence("Ctrl+C")
    clipboard = QApplication.clipboard()
    clipboard.clear()
    clipboard.setText("native text")
    line = QLineEdit(window)
    line.show()
    line.setFocus()
    QApplication.processEvents()
    assert QApplication.focusWidget() is line

    QTest.keyClick(line, Qt.Key.Key_V, Qt.KeyboardModifier.ControlModifier)
    QApplication.processEvents()
    assert line.text() == "native text"
    assert window.source is None

    line.selectAll()
    QTest.keyClick(line, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
    QApplication.processEvents()
    assert clipboard.text() == "native text"
    assert clipboard.image().isNull()
    line.close()


def test_copy_render_copies_rgb_and_rgba_and_reports_without_an_image(window: MainWindow) -> None:
    """Copy image preserves RGBA, rounds RGB cleanly and reports an empty canvas."""
    clipboard = QApplication.clipboard()
    rgba = np.zeros((4, 6, 4), dtype=np.uint8)
    rgba[:, :, 0] = 255
    rgba[1:3, 2:4, 3] = 255
    window._last_image = rgba
    assert window.copy_render() is True
    assert window.statusBar().currentMessage() == tr("Copied image to clipboard.")
    copied = clipboard.image()
    assert not copied.isNull()
    assert copied.width() == 6 and copied.height() == 4
    assert copied.hasAlphaChannel()
    converted = copied.convertToFormat(QImage.Format.Format_RGBA8888)
    assert converted.pixelColor(0, 0).alpha() == 0
    assert converted.pixelColor(2, 1).red() == 255
    assert converted.pixelColor(2, 1).alpha() == 255

    rgb = _solid(3, 5, (10, 20, 30))
    window._last_image = rgb
    assert window.copy_render() is True
    copied = clipboard.image()
    assert copied.width() == 5 and copied.height() == 3
    assert copied.pixelColor(1, 1).red() == 10
    assert copied.pixelColor(1, 1).blue() == 30

    window._last_image = None
    window.canvas._after = None
    assert window.copy_render() is False
    assert window.statusBar().currentMessage() == tr("No image to copy.")


def test_copy_glyph_text_matches_textout_and_fails_cleanly_in_continuous_mode(
    window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Copy glyph text writes the exact txt layout, or reports an unsupported renderer."""
    source = _gradient(32, 32)
    window.set_source(source)
    window.show_mode("glyph")
    window.spec.pixel_size = 8
    window._sync_spec_stack()
    bundle = grid_bundle(window.prepared_source, copy.deepcopy(window.spec))
    expected = render_text(
        bundle.grid,
        bundle.palette,
        bundle.renderer,
        bundle.style,
        fmt="txt",
    )
    assert window.copy_glyph_text() is True
    assert QApplication.clipboard().text() == expected
    assert expected.endswith("\n")
    assert window.statusBar().currentMessage() == tr("Copied glyph text to clipboard.")

    reports: list[str] = []
    monkeypatch.setattr(window, "report", reports.append)
    window.show_mode("glitch")
    assert window.copy_glyph_text() is False
    assert reports and "Cannot copy glyph text" in reports[0]

    reports.clear()
    window.set_source(None)
    assert window.copy_glyph_text() is False
    assert reports == [tr("Load an image before copying glyph text.")]


# --- Drag-out ----------------------------------------------------------------------


def test_build_drag_mime_and_thumbnail_are_self_contained(qapp: QApplication, tmp_path) -> None:
    """The mime payload carries the local file URL and the image; the thumbnail stays small."""
    canvas = PreviewCanvas()
    try:
        image = _qimage(_solid(200, 300, (40, 80, 120)))
        target = tmp_path / "drag.png"
        mime = canvas.build_drag_mime(target, image)
        assert mime.hasUrls()
        assert len(mime.urls()) == 1
        assert Path(mime.urls()[0].toLocalFile()) == target
        assert mime.hasImage()
        assert mime.imageData().size() == image.size()
        assert mime.imageData().pixelColor(10, 10).blue() == 120

        thumbnail = canvas.drag_thumbnail(image)
        assert thumbnail.width() <= 128
        assert thumbnail.height() <= 128
        small = canvas.drag_thumbnail(_qimage(_solid(32, 48, (1, 2, 3))))
        assert (small.width(), small.height()) == (48, 32)
    finally:
        canvas.close()


def test_ctrl_drag_uses_provider_and_plain_drag_still_pans(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Only Ctrl + left drag past the drag distance starts the drag-out; plain drag pans."""
    canvas = PreviewCanvas()
    canvas.resize(240, 200)
    canvas.show()
    QApplication.processEvents()
    try:
        canvas.set_image(_solid(100, 100, (255, 0, 0)))
        target = tmp_path / "out.png"
        called: list[int] = []

        def provider() -> Path:
            called.append(1)
            return target

        started: list[tuple[Path, QImage | None]] = []

        def fake_drag(path: Path, image: QImage | None = None) -> Qt.DropAction:
            started.append((path, image))
            return Qt.DropAction.CopyAction

        monkeypatch.setattr(canvas, "start_export_drag", fake_drag)
        canvas.set_drag_provider(provider)
        viewport = canvas.viewport()
        left = Qt.MouseButton.LeftButton

        # Plain left drag pans and never calls the provider.
        canvas.set_zoom(4.0)
        QApplication.processEvents()
        horizontal = canvas.horizontalScrollBar()
        horizontal.setValue(horizontal.maximum() // 2)
        before = horizontal.value()
        QApplication.sendEvent(
            viewport,
            _mouse(QEvent.Type.MouseButtonPress, 100, 100, left, left),
        )
        QApplication.sendEvent(
            viewport,
            _mouse(QEvent.Type.MouseMove, 60, 100, left, left),
        )
        QApplication.sendEvent(
            viewport,
            _mouse(QEvent.Type.MouseButtonRelease, 60, 100, left, left),
        )
        assert horizontal.value() == before + 40
        assert called == [] and started == []

        # Ctrl + left drag past the platform distance launches one export drag.
        ctrl = Qt.KeyboardModifier.ControlModifier
        QApplication.sendEvent(
            viewport,
            _mouse(QEvent.Type.MouseButtonPress, 100, 100, left, left, ctrl),
        )
        QApplication.sendEvent(
            viewport,
            _mouse(
                QEvent.Type.MouseMove,
                100 - QApplication.startDragDistance() - 2,
                100,
                Qt.MouseButton.NoButton,
                left,
                ctrl,
            ),
        )
        QApplication.sendEvent(
            viewport,
            _mouse(QEvent.Type.MouseButtonRelease, 40, 100, left, left, ctrl),
        )
        assert called == [1]
        assert len(started) == 1
        assert started[0][0] == target
        assert started[0][1] is not None and not started[0][1].isNull()
    finally:
        canvas.close()


def test_window_exports_png_for_drag_and_cleans_the_tempdir_on_shutdown(
    window: MainWindow,
) -> None:
    """The window provider writes an RGBA PNG and removes its temporary folder on close."""
    assert window.canvas.drag_provider() is not None
    rgba = np.zeros((6, 8, 4), dtype=np.uint8)
    rgba[:, :, 0] = 120
    rgba[:, :, 1] = 60
    rgba[2:4, 2:6, 3] = 255
    window._last_image = rgba
    path = window._export_drag_path()
    assert path is not None
    assert path.is_file()
    with PILImage.open(path) as saved:
        assert saved.mode == "RGBA"
        assert saved.size == (8, 6)
        pixels = np.asarray(saved)
        assert int(pixels[0, 0, 3]) == 0
        assert int(pixels[3, 3, 3]) == 255

    window.shutdown()
    assert not path.exists()
    assert not path.parent.exists()
