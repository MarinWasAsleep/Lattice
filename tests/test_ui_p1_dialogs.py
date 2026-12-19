"""Tests for Lot P1.6A: Text-as-Source dialog, Batch dialog, riso mix_mode, Lospec import."""

from __future__ import annotations

import http.client
import os
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np  # noqa: E402
import pytest  # noqa: E402
from PIL import Image as PILImage  # noqa: E402
from PySide6.QtCore import QSettings  # noqa: E402
from PySide6.QtGui import QColor  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog  # noqa: E402

import lattice.dither  # noqa: E402,F401  (registers the algorithms)
import lattice.effects  # noqa: E402,F401  (registers the effects)
import lattice.renderers  # noqa: E402,F401  (registers the renderers)
from lattice.modes.dither.ui import palette_panel as palette_module  # noqa: E402
from lattice.modes.dither.ui.palette_panel import (  # noqa: E402
    PALETTE_FILTER,
    PALETTE_SAVE_FILTER,
    PalettePanel,
)
from lattice.palettes.io import from_hex_list  # noqa: E402
from lattice.pipeline import PipelineSpec  # noqa: E402
from lattice.ui import batch_dialog as batch_module  # noqa: E402
from lattice.ui import export_dialog as ed  # noqa: E402
from lattice.ui.batch_dialog import BatchDialog  # noqa: E402
from lattice.ui.export_dialog import ExportDialog  # noqa: E402
from lattice.ui.text_source_dialog import (  # noqa: E402
    PREVIEW_MAX_H,
    PREVIEW_MAX_W,
    TextSourceDialog,
    _flatten_rgba_preview,
    _hex_to_qcolor,
    _qcolor_to_hex,
    _qimage,
    ask_text_source,
)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    """Return the shared offscreen QApplication."""
    app = QApplication.instance()
    return app if isinstance(app, QApplication) else QApplication([])


@pytest.fixture
def settings(tmp_path: Path) -> QSettings:
    """Return an isolated QSettings file."""
    return QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)


def _pump(cond, timeout: float = 10.0) -> bool:
    """Spin the event loop until cond() is true or the timeout expires."""
    deadline = time.monotonic() + timeout
    while not cond() and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.005)
    QApplication.processEvents()
    return bool(cond())


def _gradient(size: int = 16) -> np.ndarray:
    """Return a float32 gradient source."""
    ys, xs = np.mgrid[0:size, 0:size].astype(np.float32)
    u = xs / max(1, size - 1)
    v = ys / max(1, size - 1)
    return np.ascontiguousarray(
        np.stack([0.1 + 0.7 * u, 0.2 + 0.6 * v, 0.8 - 0.5 * u * v], axis=2),
        dtype=np.float32,
    )


def _write_png(path: Path, color: tuple[int, int, int] = (200, 30, 40)) -> None:
    """Write one small RGB PNG."""
    PILImage.new("RGB", (24, 18), color).save(path)


# --- TextSourceDialog -------------------------------------------------------------


def test_text_source_dialog_controls_and_defaults(qapp: QApplication) -> None:
    """Every control exists with its objectName and its specified default."""
    dialog = TextSourceDialog()
    try:
        assert dialog.text_edit.objectName() == "text_source_edit"
        assert dialog.text_edit.toPlainText() == "LATTICE"
        assert dialog.width_spin.objectName() == "text_source_width"
        assert (dialog.width_spin.minimum(), dialog.width_spin.maximum()) == (16, 4096)
        assert dialog.width_spin.value() == 800
        assert dialog.height_spin.objectName() == "text_source_height"
        assert dialog.height_spin.value() == 600
        assert dialog.font_size_spin.objectName() == "text_source_font_size"
        assert (dialog.font_size_spin.minimum(), dialog.font_size_spin.maximum()) == (8, 512)
        assert dialog.font_size_spin.value() == 96
        assert dialog.auto_fit_check.objectName() == "text_source_auto_fit"
        assert dialog.auto_fit_check.isChecked()
        assert dialog.align_combo.objectName() == "text_source_align"
        assert [dialog.align_combo.itemData(i) for i in range(dialog.align_combo.count())] == [
            "left",
            "center",
            "right",
        ]
        assert dialog.align_combo.currentData() == "center"
        assert dialog.fg_edit.objectName() == "text_source_fg"
        assert dialog.fg_edit.text() == "#FFFFFF"
        assert dialog.bg_edit.objectName() == "text_source_bg"
        assert dialog.bg_edit.text() == "#000000"
        assert dialog.bg_edit.isEnabled()
        assert dialog.transparent_check.objectName() == "text_source_transparent"
        assert not dialog.transparent_check.isChecked()
        dialog.transparent_check.setChecked(True)
        assert not dialog.bg_edit.isEnabled()
        dialog.transparent_check.setChecked(False)
        assert dialog.bg_edit.isEnabled()
        assert dialog.result_image() is None
    finally:
        dialog.close()
        dialog.deleteLater()


def test_text_source_dialog_renders_rgb_and_rgba(qapp: QApplication) -> None:
    """Opaque render is float32 (H, W, 3); transparent render is (H, W, 4)."""
    dialog = TextSourceDialog()
    try:
        dialog.width_spin.setValue(320)
        dialog.height_spin.setValue(200)
        image = dialog.render_image()
        assert image is not None
        assert image.shape == (200, 320, 3)
        assert image.dtype == np.float32
        # Opaque black background with white ink.
        assert image[0, 0].tolist() == [0.0, 0.0, 0.0]
        assert image.max() > 0.9
        dialog.transparent_check.setChecked(True)
        rgba = dialog.render_image()
        assert rgba is not None
        assert rgba.shape == (200, 320, 4)
        assert rgba.dtype == np.float32
        assert float(rgba[..., 3].min()) == 0.0  # transparent canvas corners
        assert float(rgba[..., 3].max()) > 0.9  # ink is opaque
        assert dialog.error_label.text() == ""
    finally:
        dialog.close()
        dialog.deleteLater()


def test_text_source_dialog_auto_fit_shrinks_long_text(qapp: QApplication) -> None:
    """A huge font on a tiny canvas still renders when auto-fit is on."""
    dialog = TextSourceDialog()
    try:
        dialog.text_edit.setPlainText("LATTICE " * 40)
        dialog.width_spin.setValue(160)
        dialog.height_spin.setValue(128)
        dialog.font_size_spin.setValue(512)
        dialog.auto_fit_check.setChecked(True)
        image = dialog.render_image()
        assert image is not None
        assert image.shape == (128, 160, 3)
        assert image.max() > 0.9  # ink landed inside the canvas
        dialog.auto_fit_check.setChecked(False)
        assert dialog.render_image() is not None  # clipped overflow, but no crash
    finally:
        dialog.close()
        dialog.deleteLater()


def test_text_source_dialog_invalid_hex_and_empty_text(qapp: QApplication) -> None:
    """A bad hex colour or an empty text returns None and explains itself."""
    dialog = TextSourceDialog()
    try:
        dialog.fg_edit.setText("not-a-color")
        assert dialog.render_image() is None
        assert "fg" in dialog.error_label.text()
        dialog.fg_edit.setText("#FF0000")
        dialog.text_edit.setPlainText("")
        assert dialog.render_image() is None
        assert dialog.error_label.text()  # empty text is reported, not raised
        QTest.keyClicks(dialog.fg_edit, "x")  # user edit: preview updates too
        assert dialog.error_label.text()
        assert dialog.preview_label.pixmap() is not None  # label survives bad input
        dialog.fg_edit.setText("#00FF00")
        dialog.text_edit.setPlainText("OK")
        assert dialog.render_image() is not None
        assert dialog.error_label.text() == ""
    finally:
        dialog.close()
        dialog.deleteLater()


def test_text_source_dialog_accept_stores_result_image(qapp: QApplication) -> None:
    """accept() renders once and result_image() is available only afterwards."""
    dialog = TextSourceDialog()
    try:
        dialog.width_spin.setValue(128)
        dialog.height_spin.setValue(96)
        assert dialog.result_image() is None
        dialog.accept()
        result = dialog.result_image()
        assert result is not None
        assert result.shape == (96, 128, 3)
        assert dialog.result() == QDialog.DialogCode.Accepted
    finally:
        dialog.deleteLater()


def test_ask_text_source_returns_image_only_when_accepted(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ask_text_source runs exec() and returns the image on accept, None on reject."""

    def fake_exec_accept(self: TextSourceDialog) -> int:
        self.accept()
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(TextSourceDialog, "exec", fake_exec_accept)
    image = ask_text_source()
    assert image is not None
    assert image.shape == (600, 800, 3)
    assert image.dtype == np.float32

    monkeypatch.setattr(
        TextSourceDialog, "exec", lambda self: QDialog.DialogCode.Rejected
    )
    assert ask_text_source() is None


def test_text_source_qimage_has_no_shear_on_odd_width(qapp: QApplication) -> None:
    """_qimage passes an explicit bytesPerLine: a 101-wide RGB888 image is not sheared."""
    height, width = 60, 101
    ys = np.arange(height, dtype=np.float32)[:, None]
    red = (ys * 4 % 256) / 255.0
    image = np.zeros((height, width, 3), dtype=np.float32)
    image[..., 0] = red
    image[..., 2] = 1.0 - red
    qimg = _qimage(image)
    assert (qimg.width(), qimg.height()) == (width, height)
    for y in range(height):
        expected = int(y * 4 % 256)
        assert qimg.pixelColor(0, y).red() == expected
        assert qimg.pixelColor(width - 1, y).red() == expected
    rgba = np.zeros((10, 33, 4), dtype=np.float32)
    rgba[..., 3] = 1.0
    assert _qimage(rgba).pixelColor(0, 0).alpha() == 255


def test_text_source_dialog_preview_scales_padding_on_wide_canvases(
    qapp: QApplication,
) -> None:
    """1024x200 / 1920x300 / 101x60 previews render without 'padding leaves no room'."""
    dialog = TextSourceDialog()
    try:
        dialog.auto_fit_check.setChecked(False)  # worst case: no auto-fit rescue
        for width, height in ((1024, 200), (1920, 300), (101, 60)):
            dialog.width_spin.setValue(width)
            dialog.height_spin.setValue(height)
            dialog.update_preview()
            assert dialog.error_label.text() == ""
            pixmap = dialog.preview_label.pixmap()
            assert pixmap is not None
            assert 0 < pixmap.width() <= PREVIEW_MAX_W
            assert 0 < pixmap.height() <= PREVIEW_MAX_H
    finally:
        dialog.close()
        dialog.deleteLater()


def test_text_source_dialog_renders_tiny_canvases(qapp: QApplication) -> None:
    """16x16 and 64x16 canvases render: the padding scales down with the canvas."""
    dialog = TextSourceDialog()
    try:
        for width, height in ((16, 16), (64, 16)):
            dialog.width_spin.setValue(width)
            dialog.height_spin.setValue(height)
            image = dialog.render_image()
            assert image is not None
            assert image.shape == (height, width, 3)
            assert dialog.error_label.text() == ""
    finally:
        dialog.close()
        dialog.deleteLater()


def test_text_source_dialog_rgba_preview_uses_checkerboard(qapp: QApplication) -> None:
    """A transparent render is composited over the 26/36 grey checkerboard for display."""
    rgba = np.zeros((16, 16, 4), dtype=np.float32)
    rgba[:, :8, 3] = 1.0  # opaque black ink on the left half
    flat = _flatten_rgba_preview(rgba)
    assert flat.shape == (16, 16, 3)
    assert flat[0, 0].tolist() == [0.0, 0.0, 0.0]  # ink stays pure black
    assert flat[0, 15].tolist() == pytest.approx([26 / 255.0] * 3)  # dark cell
    assert flat[8, 15].tolist() == pytest.approx([36 / 255.0] * 3)  # light cell
    dialog = TextSourceDialog()
    try:
        dialog.transparent_check.setChecked(True)
        dialog.width_spin.setValue(320)
        dialog.height_spin.setValue(200)
        dialog.update_preview()
        assert dialog.error_label.text() == ""
        assert dialog.preview_label.pixmap() is not None
    finally:
        dialog.close()
        dialog.deleteLater()


def test_text_source_hex_alpha_roundtrip() -> None:
    """The pipette reads #RRGGBBAA as RGB+A (alpha in AA, not ARGB) and writes AA back."""
    color = _hex_to_qcolor("#FF000080")
    assert color.getRgb() == (255, 0, 0, 128)  # 0x80 is the alpha, red stays 0xFF
    assert _qcolor_to_hex(color) == "#FF000080"
    assert _qcolor_to_hex(QColor(10, 20, 30)) == "#0A141E"
    assert not _hex_to_qcolor("not-a-color").isValid()


# --- BatchDialog ------------------------------------------------------------------


def _make_input_tree(tmp_path: Path) -> Path:
    """Create an input folder with two PNGs, one nested PNG and one corrupt file."""
    input_dir = tmp_path / "in"
    (input_dir / "sub").mkdir(parents=True)
    _write_png(input_dir / "a.png", (200, 30, 40))
    _write_png(input_dir / "b.png", (30, 200, 40))
    _write_png(input_dir / "sub" / "c.png", (30, 40, 200))
    (input_dir / "broken.png").write_bytes(b"this is not an image")
    return input_dir


def test_batch_dialog_controls(qapp: QApplication) -> None:
    """Every control exists with its objectName and the documented default."""
    dialog = BatchDialog(PipelineSpec())
    try:
        assert dialog.input_edit.objectName() == "batch_input_dir"
        assert dialog.output_edit.objectName() == "batch_output_dir"
        assert dialog.recursive_check.objectName() == "batch_recursive"
        assert not dialog.recursive_check.isChecked()
        assert dialog.format_combo.objectName() == "batch_format"
        assert [dialog.format_combo.itemData(i) for i in range(dialog.format_combo.count())] == [
            "png",
            "webp",
        ]
        assert dialog.jobs_spin.objectName() == "batch_jobs"
        assert (dialog.jobs_spin.minimum(), dialog.jobs_spin.maximum()) == (1, 16)
        assert dialog.jobs_spin.value() == min(4, max(1, os.cpu_count() or 1))
        assert dialog.progress_bar.objectName() == "batch_progress"
        assert dialog.status_label.objectName() == "batch_status"
        assert dialog.run_button.objectName() == "batch_run"
        assert dialog.cancel_button.objectName() == "batch_cancel"
        assert dialog.close_button.objectName() == "batch_close"
    finally:
        dialog.close()
        dialog.deleteLater()


def test_batch_dialog_refuses_missing_and_identical_folders(
    qapp: QApplication, tmp_path: Path
) -> None:
    """A missing input or input == output is refused in the status label, no thread."""
    dialog = BatchDialog(PipelineSpec())
    try:
        dialog.input_edit.setText(str(tmp_path / "does-not-exist"))
        dialog.output_edit.setText(str(tmp_path / "out"))
        dialog.start_batch()
        assert "not found" in dialog.status_label.text()
        assert dialog._thread is None
        assert dialog.run_button.isEnabled()

        dialog.input_edit.setText(str(tmp_path))
        dialog.output_edit.setText(str(tmp_path))
        dialog.start_batch()
        assert "differ" in dialog.status_label.text()
        assert dialog._thread is None
        assert dialog.run_button.isEnabled()
    finally:
        dialog.close()
        dialog.deleteLater()


def test_batch_dialog_renders_folder_recursively_webp_jobs2(
    qapp: QApplication, tmp_path: Path
) -> None:
    """A recursive WebP batch with jobs=2 mirrors the tree and counts the failure."""
    input_dir = _make_input_tree(tmp_path)
    output_dir = tmp_path / "out"
    dialog = BatchDialog(PipelineSpec(algorithm_id=None, palette=None))
    results: list[tuple[int, int]] = []
    dialog.finished_batch.connect(lambda ok, ko: results.append((ok, ko)))
    try:
        dialog.input_edit.setText(str(input_dir))
        dialog.output_edit.setText(str(output_dir))
        dialog.recursive_check.setChecked(True)
        dialog.format_combo.setCurrentIndex(dialog.format_combo.findData("webp"))
        dialog.jobs_spin.setValue(2)
        dialog.start_batch()
        assert dialog._thread is not None
        assert _pump(lambda: bool(results)), "the batch never finished"
        succeeded, failed = results[0]
        assert (succeeded, failed) == (3, 1)
        assert (output_dir / "a.webp").is_file()
        assert (output_dir / "b.webp").is_file()
        assert (output_dir / "sub" / "c.webp").is_file()
        assert not (output_dir / "broken.webp").exists()
        with PILImage.open(output_dir / "sub" / "c.webp") as handle:
            assert handle.format == "WEBP"
            assert handle.size == (24, 18)
        assert dialog.progress_bar.maximum() == 4
        assert dialog.progress_bar.value() == 4
        assert dialog._thread is None  # released by the done handler
        assert dialog.run_button.isEnabled()
    finally:
        dialog.close()
        dialog.deleteLater()


def test_batch_dialog_png_sequential_not_recursive(qapp: QApplication, tmp_path: Path) -> None:
    """jobs=1 and no recursion processes only the top-level files as PNG."""
    input_dir = _make_input_tree(tmp_path)
    output_dir = tmp_path / "out_png"
    dialog = BatchDialog(PipelineSpec(algorithm_id=None, palette=None))
    results: list[tuple[int, int]] = []
    dialog.finished_batch.connect(lambda ok, ko: results.append((ok, ko)))
    try:
        dialog.input_edit.setText(str(input_dir))
        dialog.output_edit.setText(str(output_dir))
        dialog.format_combo.setCurrentIndex(dialog.format_combo.findData("png"))
        dialog.jobs_spin.setValue(1)
        dialog.start_batch()
        assert _pump(lambda: bool(results))
        assert results[0] == (2, 1)
        assert (output_dir / "a.png").is_file()
        assert (output_dir / "b.png").is_file()
        assert not (output_dir / "sub").exists()
        with PILImage.open(output_dir / "a.png") as handle:
            assert handle.format == "PNG"
    finally:
        dialog.close()
        dialog.deleteLater()


def test_batch_dialog_cancel_is_cooperative(qapp: QApplication, tmp_path: Path,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancel stops the pool with cancel_futures and reports partial counts."""
    input_dir = tmp_path / "many"
    input_dir.mkdir()
    for index in range(12):
        _write_png(input_dir / f"img{index:02d}.png")
    output_dir = tmp_path / "out_many"

    real_render = batch_module.render_studio_rgb8

    def slow_render(image, spec, **kwargs):  # noqa: ANN001, ANN202
        time.sleep(0.05)
        return real_render(image, spec, **kwargs)

    monkeypatch.setattr(batch_module, "render_studio_rgb8", slow_render)
    dialog = BatchDialog(PipelineSpec(algorithm_id=None, palette=None))
    results: list[tuple[int, int]] = []
    dialog.finished_batch.connect(lambda ok, ko: results.append((ok, ko)))
    try:
        dialog.input_edit.setText(str(input_dir))
        dialog.output_edit.setText(str(output_dir))
        dialog.jobs_spin.setValue(4)
        dialog.start_batch()
        dialog.cancel_batch()
        assert _pump(lambda: bool(results)), "the cancelled batch never finished"
        succeeded, failed = results[0]
        assert succeeded + failed < 12  # stopped before the end
        assert dialog._cancel.is_set()
        assert dialog._thread is None
        assert dialog.run_button.isEnabled()
    finally:
        dialog.close()
        dialog.deleteLater()


def test_batch_dialog_close_stops_the_thread(qapp: QApplication, tmp_path: Path,
                                             monkeypatch: pytest.MonkeyPatch) -> None:
    """Closing the dialog mid-batch leaves no QThread running behind."""
    input_dir = tmp_path / "many2"
    input_dir.mkdir()
    for index in range(8):
        _write_png(input_dir / f"img{index}.png")

    real_render = batch_module.render_studio_rgb8

    def slow_render(image, spec, **kwargs):  # noqa: ANN001, ANN202
        time.sleep(0.05)
        return real_render(image, spec, **kwargs)

    monkeypatch.setattr(batch_module, "render_studio_rgb8", slow_render)
    dialog = BatchDialog(PipelineSpec(algorithm_id=None, palette=None))
    dialog.input_edit.setText(str(input_dir))
    dialog.output_edit.setText(str(tmp_path / "out2"))
    dialog.jobs_spin.setValue(2)
    dialog.start_batch()
    thread = dialog._thread
    assert thread is not None and thread.isRunning()
    QApplication.processEvents()
    dialog.close()  # must cancel and join the worker thread
    assert dialog._thread is None
    assert not thread.isRunning()
    assert not dialog._running
    dialog.deleteLater()
    QApplication.processEvents()


def test_batch_dialog_refuses_output_inside_input_when_recursive(
    qapp: QApplication, tmp_path: Path
) -> None:
    """In recursive mode an output folder inside the input folder is refused."""
    input_dir = _make_input_tree(tmp_path)
    dialog = BatchDialog(PipelineSpec())
    try:
        dialog.input_edit.setText(str(input_dir))
        dialog.output_edit.setText(str(input_dir / "out"))
        dialog.recursive_check.setChecked(True)
        dialog.start_batch()
        assert "inside the input folder" in dialog.status_label.text()
        assert dialog._thread is None
        assert dialog.run_button.isEnabled()
    finally:
        dialog.close()
        dialog.deleteLater()


def test_batch_dialog_refuses_output_that_is_an_existing_file(
    qapp: QApplication, tmp_path: Path
) -> None:
    """An output path that exists as a regular file is refused before any thread."""
    input_dir = _make_input_tree(tmp_path)
    out_file = tmp_path / "plain_file.txt"
    out_file.write_text("not a folder", encoding="utf-8")
    dialog = BatchDialog(PipelineSpec())
    try:
        dialog.input_edit.setText(str(input_dir))
        dialog.output_edit.setText(str(out_file))
        dialog.start_batch()
        assert "not a folder" in dialog.status_label.text()
        assert dialog._thread is None
        assert dialog.run_button.isEnabled()
    finally:
        dialog.close()
        dialog.deleteLater()


def test_plan_destinations_suffixes_colliding_stems(tmp_path: Path) -> None:
    """a.png + a.jpg map to a_png.png and a_jpg.png; unique stems stay untouched."""
    files = [tmp_path / "a.jpg", tmp_path / "a.png", tmp_path / "b.png"]
    plan = batch_module.plan_destinations(files, tmp_path / "out", tmp_path, "png", False)
    assert plan[tmp_path / "a.jpg"] == tmp_path / "out" / "a_jpg.png"
    assert plan[tmp_path / "a.png"] == tmp_path / "out" / "a_png.png"
    assert plan[tmp_path / "b.png"] == tmp_path / "out" / "b.png"
    assert len(set(plan.values())) == len(plan)


def test_batch_dialog_disambiguates_destination_collisions(
    qapp: QApplication, tmp_path: Path
) -> None:
    """a.png + a.jpg in one folder write a_png.png and a_jpg.png without overwriting."""
    input_dir = tmp_path / "in"
    input_dir.mkdir()
    _write_png(input_dir / "a.png", (200, 30, 40))
    PILImage.new("RGB", (24, 18), (30, 200, 40)).save(input_dir / "a.jpg")
    output_dir = tmp_path / "out"
    dialog = BatchDialog(PipelineSpec(algorithm_id=None, palette=None))
    results: list[tuple[int, int]] = []
    dialog.finished_batch.connect(lambda ok, ko: results.append((ok, ko)))
    try:
        dialog.input_edit.setText(str(input_dir))
        dialog.output_edit.setText(str(output_dir))
        dialog.jobs_spin.setValue(2)  # pool path: the risky one for overwrites
        dialog.start_batch()
        assert _pump(lambda: bool(results)), "the batch never finished"
        assert results[0] == (2, 0)
        assert not (output_dir / "a.png").exists()
        assert (output_dir / "a_png.png").is_file()
        assert (output_dir / "a_jpg.png").is_file()
        for name in ("a_png.png", "a_jpg.png"):
            with PILImage.open(output_dir / name) as handle:
                assert handle.format == "PNG"
                assert handle.size == (24, 18)
    finally:
        dialog.close()
        dialog.deleteLater()


def test_batch_dialog_reports_collect_oserror(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An OSError from collect_images reaches the status label, unlike an empty folder."""
    input_dir = _make_input_tree(tmp_path)

    def boom(path, recursive):  # noqa: ANN001, ANN202
        raise OSError("permission denied")

    monkeypatch.setattr(batch_module, "collect_images", boom)
    dialog = BatchDialog(PipelineSpec(algorithm_id=None, palette=None))
    results: list[tuple[int, int]] = []
    dialog.finished_batch.connect(lambda ok, ko: results.append((ok, ko)))
    try:
        dialog.input_edit.setText(str(input_dir))
        dialog.output_edit.setText(str(tmp_path / "out_err"))
        dialog.start_batch()
        assert _pump(lambda: bool(results)), "the batch never finished"
        assert results[0] == (0, 0)
        assert "permission denied" in dialog.status_label.text()
    finally:
        dialog.close()
        dialog.deleteLater()


def test_batch_dialog_empty_folder_is_not_an_error(qapp: QApplication, tmp_path: Path) -> None:
    """An empty input folder finishes with Done: 0 written, 0 failed, not an error."""
    empty = tmp_path / "empty"
    empty.mkdir()
    dialog = BatchDialog(PipelineSpec(algorithm_id=None, palette=None))
    results: list[tuple[int, int]] = []
    dialog.finished_batch.connect(lambda ok, ko: results.append((ok, ko)))
    try:
        dialog.input_edit.setText(str(empty))
        dialog.output_edit.setText(str(tmp_path / "out_empty"))
        dialog.start_batch()
        assert _pump(lambda: bool(results)), "the empty batch never finished"
        assert results[0] == (0, 0)
        assert "Done" in dialog.status_label.text()
    finally:
        dialog.close()
        dialog.deleteLater()


# --- ExportDialog riso mix_mode -----------------------------------------------------


def test_export_dialog_riso_mix_mode_combo(qapp: QApplication, settings: QSettings) -> None:
    """The Risograph page offers Multiply and Spectral (Kubelka-Munk)."""
    dialog = ExportDialog(_gradient(), PipelineSpec(algorithm_id=None, palette=None),
                          settings=settings)
    try:
        dialog.format_box.setCurrentIndex(ed.FORMATS.index("riso"))
        combo = dialog.riso_mix_mode
        assert combo.objectName() == "export_riso_mix_mode"
        assert [(combo.itemText(i), combo.itemData(i)) for i in range(combo.count())] == [
            ("Multiply", "multiply"),
            ("Spectral (Kubelka-Munk)", "spectral"),
        ]
        assert combo.currentData() == "multiply"
    finally:
        dialog.close()
        dialog.deleteLater()


def test_export_dialog_riso_mix_mode_reaches_write_riso(
    qapp: QApplication, tmp_path: Path, settings: QSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Selecting spectral in the riso tab forwards mix_mode='spectral' to write_riso."""
    dialog = ExportDialog(_gradient(), PipelineSpec(algorithm_id=None, palette=None),
                          settings=settings)
    captured: dict[str, object] = {}

    def fake_riso(image, target, **kwargs):  # noqa: ANN001, ANN202, ANN003
        captured.update(kwargs)
        return [Path(target)]

    monkeypatch.setattr(ed, "write_riso", fake_riso)
    try:
        dialog.format_box.setCurrentIndex(ed.FORMATS.index("riso"))
        dialog.path_edit.setText(str(tmp_path / "plate.pdf"))
        dialog.export_now()
        assert captured["mix_mode"] == "multiply"
        assert dialog._capture_request().riso_mix_mode == "multiply"

        dialog.riso_mix_mode.setCurrentIndex(dialog.riso_mix_mode.findData("spectral"))
        dialog.export_now()
        assert captured["mix_mode"] == "spectral"
        assert dialog._capture_request().riso_mix_mode == "spectral"

        # Another format keeps the default instead of touching the riso page.
        dialog.format_box.setCurrentIndex(ed.FORMATS.index("png"))
        assert dialog._capture_request().riso_mix_mode == "multiply"
    finally:
        dialog.close()
        dialog.deleteLater()


def test_export_dialog_mix_mode_survives_a_deleted_riso_page(
    qapp: QApplication, settings: QSettings
) -> None:
    """Once the riso page is deleteLater() (Glitch keeps PNG/GIF only), other formats
    still capture a default mix_mode without touching the dead widget."""
    dialog = ExportDialog(_gradient(), PipelineSpec(algorithm_id=None, palette=None),
                          settings=settings)
    try:
        riso_page = dialog.stack.widget(ed.FORMATS.index("riso"))
        dialog.format_box.setCurrentIndex(ed.FORMATS.index("png"))
        riso_page.deleteLater()
        QApplication.processEvents()
        request = dialog._capture_request()
        assert request.kind == "png"
        assert request.riso_mix_mode == "multiply"
    finally:
        dialog.close()
        dialog.deleteLater()


# --- PalettePanel Lospec / filters --------------------------------------------------


def test_palette_filters_cover_txt_aco_ase() -> None:
    """The open filter accepts .hex/.gpl/.txt/.aco/.ase; save stays .hex/.gpl/.txt."""
    assert PALETTE_FILTER == "Palettes (*.hex *.gpl *.txt *.aco *.ase);;All files (*)"
    for suffix in ("*.hex", "*.gpl", "*.txt"):
        assert suffix in PALETTE_SAVE_FILTER
    assert "*.aco" not in PALETTE_SAVE_FILTER
    assert "*.ase" not in PALETTE_SAVE_FILTER


def test_palette_panel_lospec_button_keeps_panel_narrow(qapp: QApplication) -> None:
    """The Lospec button sits with Import/Export and the panel stays <= 320 px."""
    from PySide6.QtGui import QFontInfo

    panel = PalettePanel()
    try:
        button = panel.lospec_button
        assert button.objectName() == "palette_lospec_button"
        assert button.text() == "Lospec…"
        row = button.parentWidget().layout()
        assert row is not None
        if not QFontInfo(panel.font()).family():
            pytest.skip(
                "Qt offscreen on this platform has no font database "
                "(dummy 12 px/glyph metrics cannot measure label widths)"
            )
        assert panel.sizeHint().width() <= 320
    finally:
        panel.close()
        panel.deleteLater()


def test_palette_panel_imports_txt_palette(qapp: QApplication, tmp_path: Path) -> None:
    """A Paint.NET .txt file loads through import_palette and switches to Custom."""
    panel = PalettePanel()
    try:
        path = tmp_path / "demo.txt"
        path.write_text(
            "; Paint.NET Palette File\nFF0000\n00FF00\n#0000FF\n", encoding="utf-8"
        )
        panel.import_palette(path)
        assert panel.source() == "custom"
        assert panel.colors() == ["#FF0000", "#00FF00", "#0000FF"]
        assert panel.error_label.text() == ""
    finally:
        panel.close()
        panel.deleteLater()


def test_import_lospec_success(qapp: QApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    """import_lospec('pico-8') adopts the fetched colours in Custom mode."""
    panel = PalettePanel()
    palette = from_hex_list(["#FF0000", "#00FF00", "#0000FF"])
    monkeypatch.setattr(
        palette_module, "fetch_lospec_palette", lambda slug, **kw: ("Demo", palette)
    )
    try:
        assert panel.import_lospec("pico-8") is True
        assert panel.source() == "custom"
        assert panel.colors() == ["#FF0000", "#00FF00", "#0000FF"]
        assert panel.error_label.text() == ""
    finally:
        panel.close()
        panel.deleteLater()


def test_import_lospec_reports_errors_without_raising(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ValueError or an OSError from the fetch is shown and returns False."""
    panel = PalettePanel()
    try:
        def bad_slug(slug, **kw):  # noqa: ANN001, ANN202, ANN003
            raise ValueError("invalid Lospec slug")

        monkeypatch.setattr(palette_module, "fetch_lospec_palette", bad_slug)
        assert panel.import_lospec("!!!") is False
        assert "invalid Lospec slug" in panel.error_label.text()
        assert panel.source() == "builtin"  # unchanged

        def offline(slug, **kw):  # noqa: ANN001, ANN202, ANN003
            raise OSError("network down")

        monkeypatch.setattr(palette_module, "fetch_lospec_palette", offline)
        assert panel.import_lospec("pico-8") is False
        assert "network down" in panel.error_label.text()
    finally:
        panel.close()
        panel.deleteLater()


def test_import_lospec_catches_http_incomplete_read(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """http.client.IncompleteRead (not an OSError subclass) is caught and reported,
    with the wait cursor shown during the fetch and restored afterwards."""
    panel = PalettePanel()
    seen: dict[str, object] = {}

    def broken(slug, **kw):  # noqa: ANN001, ANN202, ANN003
        seen["cursor"] = QApplication.overrideCursor()
        raise http.client.IncompleteRead(b"partial body")

    monkeypatch.setattr(palette_module, "fetch_lospec_palette", broken)
    try:
        assert panel.import_lospec("pico-8") is False
        assert panel.error_label.text()  # reported in the label, not raised
        assert panel.source() == "builtin"  # unchanged
        assert seen["cursor"] is not None  # wait cursor was active during the fetch
        assert QApplication.overrideCursor() is None  # and restored in the finally
    finally:
        panel.close()
        panel.deleteLater()


# --- ExportDialog riso mix_mode enablement -------------------------------------------


def test_export_dialog_mix_mode_follows_preview_checkbox(
    qapp: QApplication, settings: QSettings
) -> None:
    """riso_mix_mode is enabled only while the overprint preview is checked."""
    dialog = ExportDialog(_gradient(), PipelineSpec(algorithm_id=None, palette=None),
                          settings=settings)
    try:
        dialog.format_box.setCurrentIndex(ed.FORMATS.index("riso"))
        assert dialog.riso_preview.isChecked()
        assert dialog.riso_mix_mode.isEnabled()  # synced at init
        dialog.riso_preview.setChecked(False)
        assert not dialog.riso_mix_mode.isEnabled()
        dialog.riso_preview.setChecked(True)
        assert dialog.riso_mix_mode.isEnabled()
    finally:
        dialog.close()
        dialog.deleteLater()
