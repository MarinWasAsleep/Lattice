"""Tests for Lot P0.1: Studio video and loop export, smart SVG, async export, dual bridge."""

from __future__ import annotations

import json
import os
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np  # noqa: E402
import pytest  # noqa: E402
from PIL import Image as PILImage  # noqa: E402
from PySide6.QtCore import QSettings  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QMessageBox  # noqa: E402

import lattice.dither  # noqa: E402,F401
import lattice.effects  # noqa: E402,F401
import lattice.renderers  # noqa: E402,F401
from lattice import axes, color  # noqa: E402
from lattice.bridge.designcraft import DesignCraftClient  # noqa: E402
from lattice.modes.glitch.export_actions import GlitchExportDialog  # noqa: E402
from lattice.pipeline import EffectInstance, PaletteSpec, PipelineSpec  # noqa: E402
from lattice.ui import export_dialog as ed  # noqa: E402
from lattice.ui.export_dialog import ExportDialog, ExportError, svg_route_for_spec  # noqa: E402
from lattice.ui.studio_worker import StudioWorker  # noqa: E402
from lattice.window import MainWindow  # noqa: E402

SVG_NS = "http://www.w3.org/2000/svg"
INKSCAPE_NS = "http://www.inkscape.org/namespaces/inkscape"
CATALOGUE_DIR = Path(__file__).resolve().parents[1] / "lattice" / "i18n"


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    """Return the shared offscreen QApplication."""
    app = QApplication.instance()
    return app if isinstance(app, QApplication) else QApplication([])


@pytest.fixture
def settings(tmp_path: Path) -> QSettings:
    """Return an isolated QSettings file for export dialog tests."""
    return QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)


@pytest.fixture
def window(qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MainWindow:
    """Build an isolated unified studio window and shut it down at teardown."""
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: None)
    built = MainWindow()
    built._settings = QSettings(str(tmp_path / "studio.ini"), QSettings.Format.IniFormat)
    built.show()
    QApplication.processEvents()
    try:
        yield built
    finally:
        built.shutdown()
        built.close()
        built.deleteLater()
        QApplication.processEvents()


def _image(size: int = 16) -> np.ndarray:
    """Return a float32 gradient source."""
    ys, xs = np.mgrid[0:size, 0:size].astype(np.float32)
    u = xs / max(1, size - 1)
    v = ys / max(1, size - 1)
    return np.ascontiguousarray(
        np.stack([0.1 + 0.7 * u, 0.2 + 0.6 * v, 0.8 - 0.5 * u * v], axis=2),
        dtype=np.float32,
    )


def _frames(count: int = 4, size: int = 16) -> list[np.ndarray]:
    """Return count RGB frames with a moving white band."""
    frames = []
    for index in range(count):
        frame = np.zeros((size, size, 3), dtype=np.uint8)
        frame[:, (index * 3) % size : (index * 3) % size + 3] = 255
        frames.append(frame)
    return frames


def _dialog(
    kind: str,
    target: Path,
    settings: QSettings,
    **kwargs: object,
) -> ExportDialog:
    """Return a dialog set to kind and pointing at target."""
    dialog = ExportDialog(_image(), PipelineSpec(), settings=settings, **kwargs)
    dialog.format_box.setCurrentIndex(ed.FORMATS.index(kind))
    dialog.path_edit.setText(str(target))
    return dialog


def _settle(predicate, timeout_ms: int = 4000) -> None:
    """Process Qt events until predicate() is true or the timeout expires."""
    deadline = time.monotonic() + timeout_ms / 1000.0
    while not predicate() and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.005)
    assert predicate(), "the asynchronous operation never finished"


def _save_button(dialog: ExportDialog):
    """Return the Save button of the dialog button box."""
    return dialog.buttons.button(QDialogButtonBox.StandardButton.Save)


def test_export_dialog_backcompat_and_animation_controls(
    qapp: QApplication, settings: QSettings
) -> None:
    """Existing widgets and format pages stay intact; loop controls have the contract defaults."""
    plain = ExportDialog(_image(), PipelineSpec(), settings=settings)
    assert plain.stack.count() == len(ed.FORMATS)
    assert [plain.format_box.itemData(i) for i in range(plain.format_box.count())] == list(
        ed.FORMATS
    )
    assert plain.anim_frames.value() == 1
    assert plain.anim_frames.minimum() == 1 and plain.anim_frames.maximum() == 240
    assert [plain.anim_axis.itemData(i) for i in range(plain.anim_axis.count())] == list(
        axes.AXES
    )
    assert not plain.anim_frames.isEnabled()
    assert plain.gif_fps.value() == 12 and plain.video_fps.value() == 12
    assert plain.gif_loop.value() == 0 and plain.background() is None
    plain.deleteLater()

    looped = ExportDialog(
        _image(), PipelineSpec(), settings=settings, loop_frames=lambda n, a, s: _frames(n)
    )
    assert looped.anim_frames.value() == 8
    assert looped.anim_frames.isEnabled()
    for kind in ("apng", "gif", "video"):
        looped.format_box.setCurrentIndex(ed.FORMATS.index(kind))
        assert looped.anim_frames.value() == 8
        assert looped.anim_axis.currentData() == "seed"
        assert looped.anim_frames.isEnabled()
    looped.deleteLater()


def test_loop_frames_drive_gif_apng_and_video(
    qapp: QApplication, settings: QSettings, tmp_path: Path
) -> None:
    """The Frames and Axis controls call loop_frames and the writers receive every frame."""
    calls: list[tuple[int, str, int]] = []

    def loop(count: int, axis: str, step: int) -> list[np.ndarray]:
        calls.append((count, axis, step))
        return _frames(count)

    dialog = _dialog("gif", tmp_path / "clip.gif", settings, loop_frames=loop)
    dialog.anim_frames.setValue(4)
    dialog.anim_axis.setCurrentIndex(dialog.anim_axis.findData("offset"))
    assert dialog.export_now() == [tmp_path / "clip.gif"]
    assert calls[-1] == (4, "offset", 1)
    with PILImage.open(tmp_path / "clip.gif") as handle:
        assert handle.n_frames == 4

    dialog.format_box.setCurrentIndex(ed.FORMATS.index("apng"))
    dialog.anim_frames.setValue(3)
    dialog.path_edit.setText(str(tmp_path / "clip.png"))
    dialog.export_now()
    with PILImage.open(tmp_path / "clip.png") as handle:
        assert handle.format == "PNG" and handle.n_frames == 3

    seen: list[list[np.ndarray]] = []

    def writer(frames: list[np.ndarray], path: Path, *, fps: int = 12) -> bool:
        seen.append(list(frames))
        path.write_bytes(b"video")
        return True

    video = _dialog("video", tmp_path / "clip.mp4", settings, loop_frames=loop, video_writer=writer)
    video.anim_frames.setValue(4)
    video.anim_axis.setCurrentIndex(video.anim_axis.findData("iterations"))
    assert video.export_now() == [tmp_path / "clip.mp4"]
    assert len(seen[-1]) == 4
    assert calls[-1] == (4, "iterations", 1)
    dialog.deleteLater()
    video.deleteLater()


def test_injected_frames_win_and_param_errors_are_clean(
    qapp: QApplication, settings: QSettings, tmp_path: Path
) -> None:
    """Injected frames bypass loop_frames; a param axis error becomes an ExportError."""
    frames = _frames(2)
    calls: list[tuple[int, str, int]] = []
    dialog = _dialog(
        "gif",
        tmp_path / "fixed.gif",
        settings,
        frames=frames,
        loop_frames=lambda n, a, s: calls.append((n, a, s)) or _frames(n),
    )
    dialog.export_now()
    assert calls == []
    with PILImage.open(tmp_path / "fixed.gif") as handle:
        assert handle.n_frames == 2
    dialog.deleteLater()

    def broken(count: int, axis: str, step: int) -> list[np.ndarray]:
        raise ValueError("param effect is not in the spec")

    failing = _dialog("gif", tmp_path / "bad.gif", settings, loop_frames=broken)
    failing.anim_axis.setCurrentIndex(failing.anim_axis.findData("param"))
    with pytest.raises(ExportError, match="param effect"):
        failing.export_now()
    assert not (tmp_path / "bad.gif").exists()
    failing._on_export()
    assert "param effect" in failing.report.text()
    failing.deleteLater()


def test_rgba_video_frames_are_flattened(
    qapp: QApplication, settings: QSettings, tmp_path: Path
) -> None:
    """RGBA frames handed to the video writer are flattened to RGB over white."""
    rgba = np.zeros((8, 8, 4), dtype=np.uint8)
    rgba[:, :, :3] = (255, 0, 0)
    rgba[0, 0, 3] = 0
    seen: list[np.ndarray] = []

    def writer(frames: list[np.ndarray], path: Path, *, fps: int = 12) -> bool:
        seen.extend(frames)
        path.write_bytes(b"video")
        return True

    dialog = _dialog("video", tmp_path / "rgba.mp4", settings, frames=[rgba], video_writer=writer)
    dialog.export_now()
    assert seen[0].shape == (8, 8, 3)
    assert tuple(seen[0][0, 0]) == (255, 255, 255)
    dialog.deleteLater()


def test_svg_exporter_hook_and_legacy_fallback(
    qapp: QApplication, settings: QSettings, tmp_path: Path
) -> None:
    """svg_exporter receives the spec, path and options; without it write_svg stays the fallback."""
    captured: dict[str, object] = {}

    def exporter(spec: PipelineSpec, target: Path, options: dict) -> list[Path]:
        captured["spec"] = spec
        captured["target"] = target
        captured["options"] = dict(options)
        target.write_text("<svg/>", encoding="utf-8")
        return [target]

    spec = PipelineSpec(
        renderer="glyph_ramp",
        renderer_style={"ramp": "@%#*+=-:. "},
    )
    target = tmp_path / "smart.svg"
    dialog = ExportDialog(_image(), spec, settings=settings, svg_exporter=exporter)
    dialog.format_box.setCurrentIndex(ed.FORMATS.index("svg"))
    dialog.path_edit.setText(str(target))
    dialog.cell.setValue(2)
    dialog.background_edit.setText("#102030")
    dialog.svg_stroke_width.setValue(1.5)
    dialog.svg_unit.setCurrentIndex(dialog.svg_unit.findData("mm"))
    dialog.svg_vpype.setChecked(True)
    assert dialog.export_now() == [target]
    assert captured["spec"] == spec and captured["target"] == target
    options = captured["options"]
    assert options["cell"] == 2 and options["background"] == "#102030"
    assert options["stroke_width"] == pytest.approx(1.5)
    assert options["unit"] == "mm" and options["vpype"] is True
    dialog.deleteLater()

    legacy = ExportDialog(_image(), spec, settings=settings)
    legacy.format_box.setCurrentIndex(ed.FORMATS.index("svg"))
    old_target = tmp_path / "legacy.svg"
    legacy.path_edit.setText(str(old_target))
    legacy.export_now()
    text = old_target.read_text(encoding="utf-8")
    assert "<svg" in text and "<path" in text and "<text" not in text
    legacy.deleteLater()


def test_svg_route_selection_and_smart_export(
    window: MainWindow, tmp_path: Path
) -> None:
    """The smart SVG route sends plotter to paths, glyph layouts to text and the rest to pixels."""
    window.set_source(_image(32))
    base = PipelineSpec()

    plotter = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="bw"),
        pixel_size=4,
        renderer="plotter",
        renderer_style={"mode": "hatching", "background": "#ffffff"},
    )
    text_spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="bw"),
        pixel_size=6,
        renderer="glyph_ramp",
        renderer_style={"ramp": "@%#*+=-:. "},
    )
    pixel_spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="bw"),
        pixel_size=4,
        renderer="pixel",
    )
    placed_spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="bw"),
        pixel_size=4,
        renderer="placed",
    )
    with_effect = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="bw"),
        pixel_size=6,
        renderer="glyph_ramp",
        post_effects=[EffectInstance("noise", {"amount": 0.1})],
    )
    assert svg_route_for_spec(base) == "pixels"
    assert svg_route_for_spec(plotter) == "plotter"
    assert svg_route_for_spec(text_spec) == "text"
    assert svg_route_for_spec(pixel_spec) == "pixels"
    assert svg_route_for_spec(placed_spec) == "pixels"
    assert svg_route_for_spec(with_effect) == "pixels"

    plotter_target = tmp_path / "plotter.svg"
    window._export_svg_smart(
        plotter,
        plotter_target,
        {"cell": 1, "background": None, "stroke_width": 1.5, "unit": "mm", "vpype": False},
    )
    root = ET.fromstring(plotter_target.read_text(encoding="utf-8"))
    groups = [child for child in root if child.tag == f"{{{SVG_NS}}}g"]
    assert groups and all(group.get(f"{{{INKSCAPE_NS}}}groupmode") == "layer" for group in groups)
    assert all(group.get("fill") == "none" for group in groups)
    assert root.get("width") == "32mm"
    paths = list(root.iter(f"{{{SVG_NS}}}path"))
    assert paths and all(not path.get("d", "").rstrip().endswith(("z", "Z")) for path in paths)

    text_target = tmp_path / "text.svg"
    window._export_svg_smart(
        text_spec, text_target, {"cell": 1, "background": None}
    )
    root = ET.fromstring(text_target.read_text(encoding="utf-8"))
    assert root.findall(f".//{{{SVG_NS}}}text")

    pixel_target = tmp_path / "pixel.svg"
    window._export_svg_smart(
        pixel_spec, pixel_target, {"cell": 1, "background": None}
    )
    pixel_text = pixel_target.read_text(encoding="utf-8")
    assert "<path" in pixel_text and "<text" not in pixel_text

    effect_target = tmp_path / "effect.svg"
    window._export_svg_smart(
        with_effect, effect_target, {"cell": 1, "background": None}
    )
    effect_text = effect_target.read_text(encoding="utf-8")
    assert "<path" in effect_text and "<text" not in effect_text


def test_glitch_export_dialog_exports_after_deleted_pages_settle(
    qapp: QApplication, settings: QSettings, tmp_path: Path
) -> None:
    """GlitchExportDialog still exports PNG and GIF after deleteLater() removed its pages."""
    dialog = GlitchExportDialog(
        _image(),
        PipelineSpec(),
        render_full=lambda _spec: color.to_rgb8(_image()),
        settings=settings,
        loop_frames=lambda count, axis, step: _frames(count),
    )
    QApplication.processEvents()
    png_target = tmp_path / "glitch.png"
    dialog.format_box.setCurrentIndex(dialog.format_box.findData("png"))
    dialog.path_edit.setText(str(png_target))
    assert dialog.export_now() == [png_target]
    assert png_target.is_file()

    gif_target = tmp_path / "glitch.gif"
    dialog.format_box.setCurrentIndex(dialog.format_box.findData("gif"))
    dialog.path_edit.setText(str(gif_target))
    assert dialog.export_now() == [gif_target]
    with PILImage.open(gif_target) as handle:
        assert handle.n_frames == 8
    dialog.deleteLater()
    QApplication.processEvents()


def test_async_export_runs_off_thread_and_reenables_dialog(
    qapp: QApplication, settings: QSettings, tmp_path: Path
) -> None:
    """Export button runs the render on a worker thread, disables Save and can cancel."""
    started = threading.Event()
    release = threading.Event()
    worker_thread: list[int] = []
    main_thread = threading.get_ident()
    result = color.to_rgb8(_image(16))

    def slow_render(spec: PipelineSpec) -> np.ndarray:
        worker_thread.append(threading.get_ident())
        started.set()
        release.wait(2.0)
        return result

    target = tmp_path / "async.png"
    dialog = ExportDialog(
        _image(), PipelineSpec(), settings=settings, render_full=slow_render
    )
    dialog.format_box.setCurrentIndex(ed.FORMATS.index("png"))
    dialog.path_edit.setText(str(target))
    dialog._on_export()
    assert started.wait(1.0)
    assert dialog._export_running
    assert dialog._export_thread is not None
    assert _save_button(dialog).isEnabled() is False
    assert not dialog.cancel_button.isHidden() and dialog.cancel_button.isEnabled()
    assert dialog.report.text() == "Rendering at full resolution…"
    assert worker_thread and worker_thread[0] != main_thread

    release.set()
    _settle(lambda: not dialog._export_running)
    assert target.is_file()
    assert "Exported" in dialog.report.text()
    assert _save_button(dialog).isEnabled() is True
    assert dialog.cancel_button.isHidden()
    dialog.deleteLater()


def test_cancel_stops_before_writing(
    qapp: QApplication, settings: QSettings, tmp_path: Path
) -> None:
    """Cancel requests interruption and the worker stops before writing the file."""
    started = threading.Event()
    release = threading.Event()
    result = color.to_rgb8(_image(16))

    def slow_render(spec: PipelineSpec) -> np.ndarray:
        started.set()
        release.wait(2.0)
        return result

    target = tmp_path / "cancelled.png"
    dialog = ExportDialog(
        _image(), PipelineSpec(), settings=settings, render_full=slow_render
    )
    dialog.format_box.setCurrentIndex(ed.FORMATS.index("png"))
    dialog.path_edit.setText(str(target))
    dialog._on_export()
    assert started.wait(1.0)
    dialog.cancel_button.click()
    assert "Cancelling" in dialog.report.text()
    assert dialog.cancel_button.isEnabled() is False
    release.set()
    _settle(lambda: not dialog._export_running)
    assert not target.exists()
    assert "cancelled" in dialog.report.text().lower()
    assert _save_button(dialog).isEnabled() is True
    dialog.deleteLater()


def test_reject_and_close_release_the_export_thread(
    qapp: QApplication, settings: QSettings, tmp_path: Path
) -> None:
    """Reject and close wait for the export thread so destruction never crashes Qt."""
    result = color.to_rgb8(_image(16))

    def sleepy_render(spec: PipelineSpec) -> np.ndarray:
        time.sleep(0.15)
        return result

    first = ExportDialog(
        _image(), PipelineSpec(), settings=settings, render_full=sleepy_render
    )
    first.format_box.setCurrentIndex(ed.FORMATS.index("png"))
    first.path_edit.setText(str(tmp_path / "rejected.png"))
    first._on_export()
    assert first._export_thread is not None
    first.reject()
    assert first._export_thread is None and first._export_running is False
    assert not (tmp_path / "rejected.png").exists()
    first.deleteLater()

    second = ExportDialog(
        _image(), PipelineSpec(), settings=settings, render_full=sleepy_render
    )
    second.format_box.setCurrentIndex(ed.FORMATS.index("png"))
    second.path_edit.setText(str(tmp_path / "closed.png"))
    second._on_export()
    assert second._export_thread is not None
    second.close()
    assert second._export_thread is None and second._export_running is False
    assert not (tmp_path / "closed.png").exists()
    second.deleteLater()


class _FakeHost:
    """In-process fake of an ArtCraft host client."""

    def __init__(self) -> None:
        self.placed: list[tuple[object, str]] = []

    def place_as_layer(self, img: object, name: str) -> int:
        self.placed.append((img, name))
        return 11

    def render_document(self) -> PILImage.Image:
        return PILImage.new("RGB", (12, 10), (20, 30, 40))


def test_studio_worker_bridges_both_hosts(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """StudioWorker sends to and pulls from DesignCraft through the shared discovery."""
    fake = _FakeHost()
    monkeypatch.setattr(DesignCraftClient, "discover", lambda *a, **k: fake)
    worker = StudioWorker(bridge=True)
    worker.set_source(_image(10))
    finished: list[tuple[str, int]] = []
    images: list[np.ndarray] = []
    worker.send_finished_for.connect(lambda host, layer: finished.append((host, layer)))
    worker.image_ready.connect(images.append)
    worker.request_send_designcraft(PipelineSpec())
    assert len(fake.placed) == 1
    assert finished == [("designcraft", 11)]
    worker.request_get_designcraft()
    assert images and images[0].shape == (10, 12, 3)
    assert images[0].dtype == np.float32

    errors: list[str] = []
    worker.failed.connect(errors.append)
    monkeypatch.setattr(DesignCraftClient, "discover", lambda *a, **k: None)
    worker.request_get_designcraft()
    assert errors and "DesignCraft" in errors[-1]
    worker.stop_probing()


def test_window_exposes_designcraft_actions(
    window: MainWindow, qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The File menu carries both DesignCraft actions next to the PhotoCraft pair."""
    errors: list[str] = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: errors.append(str(args[2])))
    for key in ("get_from_photocraft", "send_to_photocraft"):
        assert key in window.actions
    assert window.actions["get_from_designcraft"].text() == "Get from DesignCraft"
    assert window.actions["send_to_designcraft"].text() == "Send to DesignCraft"
    file_names = [action.objectName() for action in window.file_menu.actions()]
    for key in (
        "get_from_photocraft",
        "send_to_photocraft",
        "get_from_designcraft",
        "send_to_designcraft",
    ):
        assert key in file_names

    window.set_source(_image(12))
    sent: list[object] = []
    got: list[bool] = []
    window.send_designcraft_requested.connect(sent.append)
    window.get_designcraft_requested.connect(lambda: got.append(True))
    window.actions["send_to_designcraft"].trigger()
    assert len(sent) == 1 and sent[0] == window.spec
    assert "DesignCraft" in window.statusBar().currentMessage()
    window.actions["get_from_designcraft"].trigger()
    assert got == [True]
    _settle(lambda: any("DesignCraft" in message for message in errors))


def test_new_i18n_keys_exist_in_both_catalogues() -> None:
    """Every UI string introduced by Lot P0.1 is present in both catalogues."""
    english = json.loads((CATALOGUE_DIR / "en.json").read_text(encoding="utf-8"))
    french = json.loads((CATALOGUE_DIR / "fr.json").read_text(encoding="utf-8"))
    keys = {
        "Frames",
        "Axis",
        "Routing",
        "Unit",
        "Optimise with vpype",
        "Automatic (plotter)",
        "Automatic (text)",
        "Automatic (pixels)",
        "Cancelling…",
        "Export cancelled.",
        "No loop renderer available.",
        "Get from DesignCraft",
        "Send to DesignCraft",
        "Rendering for DesignCraft…",
        "Sent to DesignCraft as layer {layer}",
    }
    assert keys <= set(english) and keys <= set(french)
    for key in keys:
        assert english[key] == key
        assert french[key]
    for value in french.values():
        for forbidden in ("dithering", "algorithm", "strength", "density", "before", "after"):
            assert forbidden not in value.lower().split()
