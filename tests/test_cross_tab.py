"""Tests for cross-tab full-resolution image transfer (Dither <-> Glyph <-> Glitch)."""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterator
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np  # noqa: E402
import pytest  # noqa: E402
from PySide6.QtCore import QSettings  # noqa: E402
from PySide6.QtGui import QKeySequence  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox, QWidget  # noqa: E402

from lattice import color  # noqa: E402
from lattice.bridge.designcraft import DesignCraftClient  # noqa: E402
from lattice.bridge.photocraft import PhotoCraftClient  # noqa: E402
from lattice.modes.dither.ui import commands as dither_commands  # noqa: E402
from lattice.ui.worker import MAX_SOURCE_SIDE, PREVIEW_MAX_SIDE  # noqa: E402
from lattice.window import MODES, MainWindow, mode_title  # noqa: E402

ALL_TRANSFERS: tuple[tuple[str, str], ...] = (
    ("dither", "glitch"),
    ("dither", "glyph"),
    ("glyph", "dither"),
    ("glyph", "glitch"),
    ("glitch", "dither"),
    ("glitch", "glyph"),
)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    """Return the shared offscreen QApplication."""
    app = QApplication.instance()
    return app if isinstance(app, QApplication) else QApplication([])


@pytest.fixture
def window(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[MainWindow]:
    """Build an isolated unified Lattice window without reading or writing user QSettings."""
    monkeypatch.setattr(PhotoCraftClient, "discover", lambda *a, **kw: None)
    monkeypatch.setattr(DesignCraftClient, "discover", lambda *a, **kw: None)
    original_config = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    config_dir = tmp_path / "xdg_config"
    config_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_dir))
    QSettings.setPath(
        QSettings.Format.NativeFormat, QSettings.Scope.UserScope, str(config_dir)
    )
    built = MainWindow()
    built.show()
    QApplication.processEvents()
    if os.name != "nt":  # Windows stores QSettings in the registry: setPath is ignored.
        assert Path(built._settings.fileName()).is_relative_to(config_dir)
    try:
        yield built
    finally:
        built.shutdown()
        built.close()
        built.deleteLater()
        QApplication.processEvents()
        QSettings.setPath(
            QSettings.Format.NativeFormat, QSettings.Scope.UserScope, original_config
        )


def _gradient(height: int = 48, width: int = 64) -> np.ndarray:
    """Return a deterministic float32 RGB gradient image in [0, 1]."""
    ys, xs = np.mgrid[0:height, 0:width].astype(np.float32)
    u = xs / max(1, width - 1)
    v = ys / max(1, height - 1)
    img = np.stack([0.15 + 0.7 * u, 0.15 + 0.7 * v, 0.85 - 0.6 * u * v], axis=2)
    return np.ascontiguousarray(img, dtype=np.float32)


def _save_png(path: Path, image: np.ndarray) -> Path:
    """Write a float32 image as PNG on disk and return its path."""
    color.to_pil(color.to_rgb8(image)).save(path, format="PNG")
    return path


def _wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> bool:
    """Process Qt events until predicate returns True or timeout expires."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not predicate():
        QApplication.processEvents()
        time.sleep(0.005)
    return bool(predicate())


def _configure_distinct_render(window: MainWindow, mode: str, source: np.ndarray) -> None:
    """Load source into mode and configure an effect so the render differs from raw source."""
    mode_win = window.windows[mode]
    if mode == "dither":
        mode_win._set_source(source)
        # Default floyd_steinberg + bw already quantises the colour gradient to 2 colours.
    elif mode == "glyph":
        mode_win.set_source(source)
        # Default glyph_ramp already transforms pixels into glyph cells.
    elif mode == "glitch":
        mode_win.set_source(source)
        mode_win.effects_panel.add_effect("channel_shift", {"amount": 10.0})
        mode_win.sync_spec()
    else:
        raise ValueError(mode)


@pytest.mark.parametrize(("source_mode", "target_mode"), ALL_TRANSFERS)
def test_all_six_transfers_copy_rendered_output_and_switch_tab(
    window: MainWindow, source_mode: str, target_mode: str
) -> None:
    """Every directed pair transfers the full render, switches tab and renders target preview."""
    raw = _gradient(48, 64)
    window.show_mode(source_mode)
    _configure_distinct_render(window, source_mode, raw)

    source_win = window.windows[source_mode]
    target_win = window.windows[target_mode]
    expected_rgb8 = source_win.render_current_full()
    assert expected_rgb8 is not None
    assert expected_rgb8.dtype == np.uint8
    assert expected_rgb8.shape == raw.shape
    # Prove the source mode actually transformed the input, not a raw pass-through.
    assert not np.array_equal(expected_rgb8, color.to_rgb8(raw))

    ok = window.send_render_to_mode(source_mode, target_mode)
    assert ok is True
    assert QApplication.overrideCursor() is None
    assert window.current_mode() == target_mode

    expected_float = np.ascontiguousarray(
        expected_rgb8.astype(np.float32) / np.float32(255.0), dtype=np.float32
    )
    assert target_win.source is not None
    assert target_win.source.dtype == np.float32
    assert target_win.source.shape == raw.shape
    assert np.array_equal(target_win.source, expected_float)
    assert mode_title(source_mode) in target_win.statusBar().currentMessage()

    # The target tab's render worker must produce a preview for the received image.
    if target_mode == "dither":
        assert _wait_until(lambda: target_win._last_image is not None)
    else:
        assert _wait_until(lambda: target_win.canvas.qimage() is not None)


@pytest.mark.parametrize("source_mode", MODES)
def test_transfer_without_loaded_image_returns_false_with_status(
    window: MainWindow, monkeypatch: pytest.MonkeyPatch, source_mode: str
) -> None:
    """Sending from an empty tab fails cleanly with a status message and no modal dialog."""
    dialogs: list[object] = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: dialogs.append(args))

    target_mode = next(m for m in MODES if m != source_mode)
    window.show_mode(source_mode)
    assert window.windows[source_mode].source is None

    ok = window.transfer_to_mode(target_mode)
    assert ok is False
    assert QApplication.overrideCursor() is None
    assert dialogs == []
    assert window.current_mode() == source_mode
    assert window.windows[target_mode].source is None
    assert window.windows[source_mode].statusBar().currentMessage()


def test_self_transfer_and_unknown_modes_are_handled(window: MainWindow) -> None:
    """Sending to the same mode returns False; unknown mode names raise ValueError."""
    window.show_mode("dither")
    window.windows["dither"]._set_source(_gradient(24, 32))
    assert window.send_render_to_mode("dither", "dither") is False
    assert "Dither" in window.windows["dither"].statusBar().currentMessage()

    with pytest.raises(ValueError, match="unknown mode"):
        window.send_render_to_mode("unknown", "glitch")
    with pytest.raises(ValueError, match="unknown mode"):
        window.send_render_to_mode("dither", "unknown")


def test_transfer_is_non_destructive_for_disk_and_memory(
    window: MainWindow, tmp_path: Path
) -> None:
    """Transfers never modify files on disk or mutate the source tab's original image."""
    raw = _gradient(48, 64)
    disk_file = _save_png(tmp_path / "original.png", raw)
    bytes_before = disk_file.read_bytes()

    # Load from disk in Glitch, add an effect, send to Dither, then send to Glyph.
    glitch = window.windows["glitch"]
    dither = window.windows["dither"]
    glyph = window.windows["glyph"]

    assert glitch.open_path(disk_file) is True
    glitch_source_before = glitch.source.copy()
    glitch.effects_panel.add_effect("channel_shift", {"amount": 10.0})
    glitch.sync_spec()

    assert window.send_render_to_mode("glitch", "dither") is True
    assert disk_file.read_bytes() == bytes_before
    assert np.array_equal(glitch.source, glitch_source_before)
    assert glitch.source_path == disk_file
    assert dither.commands.recent.paths == []

    # Mutating target's source buffer must not affect the source tab.
    dither.source[0, 0] = 0.0
    assert np.array_equal(glitch.source, glitch_source_before)

    # Send from Dither to Glyph: Glyph receives an in-memory image with no bound disk path.
    dither_source_before = dither.source.copy()
    assert window.send_render_to_mode("dither", "glyph") is True
    assert disk_file.read_bytes() == bytes_before
    assert np.array_equal(dither.source, dither_source_before)
    assert glyph.source_path is None


@pytest.mark.parametrize(
    ("source_mode", "target_mode"),
    (("dither", "glitch"), ("glyph", "dither"), ("glitch", "glyph")),
)
def test_transfer_uses_full_resolution_not_preview_proxy(
    window: MainWindow, source_mode: str, target_mode: str
) -> None:
    """Images wider than PREVIEW_MAX_SIDE (1024px) are transferred at full resolution."""
    height, width = 64, PREVIEW_MAX_SIDE + 176
    assert width > PREVIEW_MAX_SIDE
    large = _gradient(height, width)

    window.show_mode(source_mode)
    _configure_distinct_render(window, source_mode, large)

    ok = window.send_render_to_mode(source_mode, target_mode)
    assert ok is True
    target_source = window.windows[target_mode].source
    assert target_source is not None
    assert target_source.shape == (height, width, 3)


@pytest.mark.parametrize("target_mode", MODES)
def test_receive_image_rejects_oversized_image_without_mutating_state(
    window: MainWindow, monkeypatch: pytest.MonkeyPatch, target_mode: str
) -> None:
    """An image exceeding MAX_SOURCE_SIDE (8000 px) is refused cleanly in every mode."""
    source_mode = next(m for m in MODES if m != target_mode)
    window.show_mode(source_mode)
    target_win = window.windows[target_mode]
    existing = _gradient(16, 16)
    assert target_win.receive_image(existing) is True
    previous = target_win.source.copy()

    oversized = np.zeros((MAX_SOURCE_SIDE + 1, 4, 3), dtype=np.uint8)
    monkeypatch.setattr(window.windows[source_mode], "render_current_full", lambda: oversized)

    ok = window.send_render_to_mode(source_mode, target_mode)
    assert ok is False
    assert QApplication.overrideCursor() is None
    assert window.current_mode() == source_mode
    assert np.array_equal(target_win.source, previous)
    assert str(MAX_SOURCE_SIDE) in target_win.statusBar().currentMessage()


@pytest.mark.parametrize("target_mode", MODES)
def test_receive_image_rejects_invalid_shapes_and_sanitises_non_finite_floats(
    window: MainWindow, target_mode: str
) -> None:
    """Invalid array shapes are refused; NaN, inf and out-of-range floats are sanitised."""
    target_win = window.windows[target_mode]

    for bad in (
        np.zeros((16, 16), dtype=np.float32),
        np.zeros((16, 16, 4), dtype=np.uint8),
        np.zeros((0, 16, 3), dtype=np.uint8),
    ):
        assert target_win.receive_image(bad) is False
        assert target_win.source is None
        assert target_win.statusBar().currentMessage()

    dirty = np.array(
        [
            [[np.nan, np.inf, -np.inf], [-0.5, 0.25, 2.5]],
            [[0.0, 0.5, 1.0], [1.5, -1.0, np.nan]],
        ],
        dtype=np.float32,
    )
    assert target_win.receive_image(dirty, source_label="Test") is True
    assert target_win.source is not None
    assert np.isfinite(target_win.source).all()
    expected = np.array(
        [
            [[0.0, 1.0, 0.0], [0.0, 0.25, 1.0]],
            [[0.0, 0.5, 1.0], [1.0, 0.0, 0.0]],
        ],
        dtype=np.float32,
    )
    assert np.allclose(target_win.source, expected)


def test_render_exception_during_transfer_is_caught_and_restores_cursor(
    window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exception in render_current_full returns False, logs status and restores cursor."""
    window.show_mode("glitch")

    def boom() -> np.ndarray:
        raise RuntimeError("broken pipeline")

    monkeypatch.setattr(window.windows["glitch"], "render_current_full", boom)

    ok = window.send_render_to_mode("glitch", "dither")
    assert ok is False
    assert QApplication.overrideCursor() is None
    assert window.current_mode() == "glitch"
    assert window.windows["dither"].source is None
    assert "broken pipeline" in window.windows["glitch"].statusBar().currentMessage()


def test_transfer_menu_shortcuts_and_mode_send_menus_are_wired(window: MainWindow) -> None:
    """Transfer menu, Ctrl+Shift+1..3 shortcuts and the per-mode Send to menus trigger transfer."""
    expected_shortcuts = {
        "dither": QKeySequence("Ctrl+Shift+1"),
        "glyph": QKeySequence("Ctrl+Shift+2"),
        "glitch": QKeySequence("Ctrl+Shift+3"),
    }
    attached = {action.objectName() for action in QWidget.actions(window)}
    dither_keys = {
        QKeySequence(seq).toString()
        for sequences in dither_commands.SHORTCUTS.values()
        for seq in sequences
    }
    all_object_names: list[str] = []
    for mode, expected_seq in expected_shortcuts.items():
        action = window.send_actions[mode]
        all_object_names.append(action.objectName())
        assert action.objectName() in attached
        assert action.shortcut() == expected_seq
        assert action.shortcut().toString() not in dither_keys

    # Active tab's own Send to action is disabled, the other two are enabled.
    for active in MODES:
        window.show_mode(active)
        QApplication.processEvents()
        for mode in MODES:
            assert window.send_actions[mode].isEnabled() is (mode != active)

    # Triggering the top-level menu action from Dither transfers to Glitch.
    window.show_mode("dither")
    window.windows["dither"]._set_source(_gradient(32, 40))
    window.send_actions["glitch"].trigger()
    assert window.current_mode() == "glitch"
    assert window.windows["glitch"].source is not None
    assert window.windows["glitch"].source.shape == (32, 40, 3)

    # Every mode's File > Send to menu lists the other two modes under unique names.
    for mode in MODES:
        mode_win = window.windows[mode]
        assert mode_win.send_to_menu is not None
        action_names = [a.objectName() for a in mode_win.send_to_menu.actions()]
        all_object_names.extend(action_names)
        expected_targets = [f"{mode}_menu_send_to_{other}" for other in MODES if other != mode]
        assert action_names == expected_targets
    assert len(all_object_names) == len(set(all_object_names))

    # Triggering the Glitch Send to Glyph menu action switches to Glyph with the render.
    glitch_to_glyph = next(
        a for a in window.windows["glitch"].send_to_menu.actions()
        if a.objectName() == "glitch_menu_send_to_glyph"
    )
    glitch_to_glyph.trigger()
    assert window.current_mode() == "glyph"
    assert window.windows["glyph"].source is not None
    assert window.windows["glyph"].source.shape == (32, 40, 3)

    dither_to_glyph = next(
        a for a in window.windows["dither"].send_to_menu.actions()
        if a.objectName() == "dither_menu_send_to_glyph"
    )
    window.show_mode("dither")
    dither_to_glyph.trigger()
    assert window.current_mode() == "glyph"
