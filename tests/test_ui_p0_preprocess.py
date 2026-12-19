"""Tests for Lot P0.5: print/portrait UI, Crop & Resize dialog and bleed modes."""

from __future__ import annotations

import json
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np  # noqa: E402
import pytest  # noqa: E402
from PIL import Image as PILImage  # noqa: E402
from PySide6.QtCore import QEvent, QSettings  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QDialog,
    QFormLayout,
    QLabel,
    QMessageBox,
    QPushButton,
)

import lattice.dither  # noqa: E402,F401
import lattice.effects  # noqa: E402,F401
import lattice.renderers  # noqa: E402,F401
from lattice import pipeline, preset  # noqa: E402
from lattice.i18n import tr  # noqa: E402
from lattice.pipeline import PaletteSpec, PipelineSpec  # noqa: E402
from lattice.ui import export_dialog as ed  # noqa: E402
from lattice.ui.crop_dialog import (  # noqa: E402
    ASPECT_OPTIONS,
    MAX_OUTPUT_SIDE,
    CropDialog,
)
from lattice.ui.export_dialog import ExportDialog  # noqa: E402
from lattice.ui.worker import MAX_SOURCE_SIDE, oversize_message  # noqa: E402
from lattice.window import EMPTY_TEXT, MainWindow  # noqa: E402

CATALOGUE_DIR = Path(__file__).resolve().parents[1] / "lattice" / "i18n"


class FakeSettings:
    """In-memory QSettings stand-in so no test touches the real configuration."""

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
    """Build an isolated studio window with dialogs stubbed."""
    FakeSettings.store = {}
    monkeypatch.setattr("lattice.window.QSettings", FakeSettings)
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: None)
    built = MainWindow()
    built._settings = FakeSettings("Lattice", "Lattice")
    built.show()
    QApplication.processEvents()
    try:
        yield built
    finally:
        built.shutdown()
        built.close()
        built.deleteLater()
        QApplication.processEvents()


def _source(height: int = 60, width: int = 80, channels: int = 3) -> np.ndarray:
    """Return a deterministic float32 gradient source in [0, 1]."""
    ys, xs = np.mgrid[0:height, 0:width].astype(np.float32)
    u = xs / max(1, width - 1)
    v = ys / max(1, height - 1)
    base = np.stack([0.1 + 0.8 * u, 0.1 + 0.8 * v, 0.9 - 0.7 * u * v], axis=2)
    if channels == 4:
        alpha = np.where((xs + ys) % 2 == 0, 0.25, 0.75).astype(np.float32)
        base = np.concatenate([base, alpha[:, :, None]], axis=2)
    return np.ascontiguousarray(base, dtype=np.float32)


def _pattern(height: int = 10, width: int = 10) -> np.ndarray:
    """Return a uint8 RGB pattern whose rows and columns are distinct."""
    image = np.zeros((height, width, 3), dtype=np.uint8)
    for y in range(height):
        for x in range(width):
            image[y, x] = (y * 20, x * 20, 50)
    return image


# --- CropDialog ------------------------------------------------------------------


def test_crop_dialog_shows_sizes_ratios_and_keeps_input_untouched(
    qapp: QApplication,
) -> None:
    """The dialog lists ratios, updates the computed size and copies on apply."""
    source = _source(60, 80)
    original = source.copy()
    dialog = CropDialog(source)
    try:
        assert dialog.aspect_combo.count() == len(ASPECT_OPTIONS)
        assert [
            dialog.aspect_combo.itemData(i) for i in range(dialog.aspect_combo.count())
        ] == [value for _label, value in ASPECT_OPTIONS]
        assert "80 x 60 px" in dialog.current_size_label.text()
        assert "80 x 60 px" in dialog.result_size_label.text()
        assert dialog.keep_aspect.isChecked() is True
        assert dialog.resample_combo.currentData() == "lanczos"
        dialog.aspect_combo.setCurrentIndex(dialog.aspect_combo.findData("16:9"))
        assert (dialog.width_spin.value(), dialog.height_spin.value()) == (80, 45)
        assert "80 x 45 px" in dialog.result_size_label.text()
        out = dialog.apply_to(source)
        assert out.shape == (45, 80, 3)
        assert out.dtype == np.float32
        assert not np.shares_memory(out, source)
        assert np.array_equal(source, original)
    finally:
        dialog.deleteLater()


def test_crop_dialog_resize_keep_aspect_unlock_and_resample(
    qapp: QApplication,
) -> None:
    """Aspect lock derives the other side, unlocking stretches and Nearest differs."""
    source = _source(30, 40)
    dialog = CropDialog(source)
    try:
        dialog.width_spin.setValue(20)
        assert dialog.height_spin.value() == 15
        assert "20 x 15 px" in dialog.result_size_label.text()
        assert dialog.apply_to(source).shape == (15, 20, 3)

        dialog.keep_aspect.setChecked(False)
        dialog.width_spin.setValue(10)
        dialog.height_spin.setValue(20)
        stretched = dialog.apply_to(source)
        assert stretched.shape == (20, 10, 3)

        checker = np.zeros((4, 4, 3), dtype=np.float32)
        checker[:, ::2] = 1.0
        nearest = CropDialog(checker)
        lanczos = CropDialog(checker)
        try:
            for child, resample in ((nearest, "nearest"), (lanczos, "lanczos")):
                child.keep_aspect.setChecked(False)
                child.resample_combo.setCurrentIndex(
                    child.resample_combo.findData(resample)
                )
                child.width_spin.setValue(3)
                child.height_spin.setValue(3)
            out_nearest = nearest.apply_to(checker)
            out_lanczos = lanczos.apply_to(checker)
            assert out_nearest.shape == (3, 3, 3)
            assert out_lanczos.shape == (3, 3, 3)
            assert not np.array_equal(out_nearest, out_lanczos)
        finally:
            nearest.deleteLater()
            lanczos.deleteLater()
    finally:
        dialog.deleteLater()


def test_crop_dialog_preserves_alpha_and_uses_injected_translator(
    qapp: QApplication,
) -> None:
    """RGBA keeps four channels and every label goes through the injected tr."""
    source = _source(10, 8, channels=4)
    dialog = CropDialog(
        source,
        tr=lambda key, **kwargs: f"[{key}]",
    )
    try:
        assert dialog.windowTitle() == "[Crop / Resize]"
        labels = [label.text() for label in dialog.findChildren(QLabel)]
        assert "[Current size]" in labels
        assert "[New size]" in labels
        dialog.aspect_combo.setCurrentIndex(dialog.aspect_combo.findData("1:1"))
        out = dialog.apply_to(source)
        assert out.shape == (8, 8, 4)
        assert np.array_equal(source, _source(10, 8, channels=4))
    finally:
        dialog.deleteLater()


# --- Window pre-treatment UI ------------------------------------------------------


def test_window_preprocess_defaults_empty_state_and_menu_action(
    window: MainWindow,
) -> None:
    """Defaults are strict no-ops, the empty state is translated and Edit has Crop."""
    assert window.spec.black_point == 0.0
    assert window.spec.white_point == 1.0
    assert window.spec.bw_mixer is None
    assert window.spec.lab2000_weights == (1.0, 1.0, 1.0)
    assert window.black_point_spin.value() == 0.0
    assert window.white_point_spin.value() == 100.0
    assert window.bw_mixer_switch.isChecked() is False
    assert window.bw_mixer_options.isHidden() is True
    assert window.lab_weights_row.isHidden() is True
    assert window.empty.message() == tr(EMPTY_TEXT)
    assert window.actions["crop_resize"].text() == tr("Crop / Resize…")
    names = [
        action.objectName()
        for action in window.edit_menu.actions()
        if not action.isSeparator()
    ]
    assert "crop_resize" in names
    assert names.index("crop_resize") < names.index("randomize")


def test_window_black_and_white_points_map_and_clamp(window: MainWindow) -> None:
    """The percentage spins map to [0, 1] and black never crosses white."""
    window.black_point_spin.setValue(25.0)
    assert window.spec.black_point == pytest.approx(0.25)
    window.white_point_spin.setValue(60.0)
    assert window.spec.white_point == pytest.approx(0.60)
    window.black_point_spin.setValue(90.0)
    assert window.spec.black_point <= window.spec.white_point
    assert window.spec.black_point == pytest.approx(0.60)
    assert window.black_point_spin.value() == pytest.approx(60.0)
    window.spec.black_point = 0.2
    window.spec.white_point = 0.8
    window._sync_all()
    assert window.black_point_spin.value() == pytest.approx(20.0)
    assert window.white_point_spin.value() == pytest.approx(80.0)


def test_window_bw_mixer_controls_visibility_presets_and_channels(
    window: MainWindow,
) -> None:
    """The switch toggles the mixer and shows or hides presets and channel spins."""
    window.section_advanced.set_expanded(True)
    QApplication.processEvents()
    assert window.bw_mixer_switch.isChecked() is False
    assert not window.bw_mixer_options.isVisible()
    assert not window.bw_mixer_preset.isVisible()
    assert not window.bw_mixer_red.isVisible()

    window.bw_mixer_switch.setChecked(True)
    QApplication.processEvents()
    assert window.spec.bw_mixer == pytest.approx((0.30, 0.59, 0.11))
    assert window.bw_mixer_options.isVisible()
    assert window.bw_mixer_preset.isVisible()
    assert window.bw_mixer_red.isVisible()
    assert window.bw_mixer_green.isVisible()
    assert window.bw_mixer_blue.isVisible()

    preset_index = window.bw_mixer_preset.findData("High contrast")
    assert preset_index >= 0
    window.bw_mixer_preset.setCurrentIndex(preset_index)
    assert window.spec.bw_mixer == pytest.approx((1.10, -0.05, -0.05))
    assert window.bw_mixer_red.value() == pytest.approx(1.10)
    assert window.bw_mixer_green.value() == pytest.approx(-0.05)
    assert window.bw_mixer_blue.value() == pytest.approx(-0.05)

    window.bw_mixer_green.setValue(0.20)
    assert window.spec.bw_mixer == pytest.approx((1.10, 0.20, -0.05))

    window.bw_mixer_switch.setChecked(False)
    QApplication.processEvents()
    assert window.spec.bw_mixer is None
    assert not window.bw_mixer_options.isVisible()
    assert not window.bw_mixer_preset.isVisible()
    assert not window.bw_mixer_red.isVisible()


def test_window_lab_weights_under_metric_and_visible_only_on_lab2000(
    window: MainWindow,
) -> None:
    """kL, kC and kH sit under Colour metric and only show for the lab2000 metric."""
    window.section_advanced.set_expanded(True)
    window.advanced_tabs.setCurrentWidget(window.algorithm_panel)
    QApplication.processEvents()
    form = window.algorithm_panel.layout().itemAt(0).layout()
    assert isinstance(form, QFormLayout)
    metric_row = form.getWidgetPosition(window.algorithm_panel.metric_combo)[0]
    lab_row = form.getWidgetPosition(window.lab_weights_row)[0]
    assert lab_row == metric_row + 1
    assert not window.lab_weights_row.isVisible()
    assert not window.lab_weights_label.isVisible()

    combo = window.algorithm_panel.metric_combo
    combo.setCurrentIndex(combo.findData("lab2000"))
    QApplication.processEvents()
    assert window.spec.color_metric == "lab2000"
    assert window.lab_weights_row.isVisible()
    assert window.lab_weights_label.isVisible()
    assert window.lab_kl_spin.isVisible()
    assert window.lab_kc_spin.isVisible()
    assert window.lab_kh_spin.isVisible()

    window.lab_kl_spin.setValue(2.50)
    window.lab_kc_spin.setValue(0.50)
    window.lab_kh_spin.setValue(1.50)
    assert window.spec.lab2000_weights == pytest.approx((2.50, 0.50, 1.50))

    combo.setCurrentIndex(combo.findData("oklab"))
    QApplication.processEvents()
    assert window.spec.color_metric == "oklab"
    assert not window.lab_weights_row.isVisible()
    assert not window.lab_weights_label.isVisible()


def test_window_reset_adjust_resets_preprocess_fields(window: MainWindow) -> None:
    """Reset Adjust restores points and mixer, and updates the inspector widgets."""
    window.section_advanced.set_expanded(True)
    window.black_point_spin.setValue(25.0)
    window.white_point_spin.setValue(75.0)
    window.bw_mixer_switch.setChecked(True)
    assert window.spec.black_point == pytest.approx(0.25)
    assert window.spec.white_point == pytest.approx(0.75)
    assert window.spec.bw_mixer is not None
    reset = window.dither_adjust.findChild(QPushButton, "dither_adjust_reset")
    assert reset is not None
    reset.click()
    QApplication.processEvents()
    assert window.spec.black_point == 0.0
    assert window.spec.white_point == 1.0
    assert window.spec.bw_mixer is None
    assert window.black_point_spin.value() == 0.0
    assert window.white_point_spin.value() == 100.0
    assert window.bw_mixer_switch.isChecked() is False
    assert not window.bw_mixer_options.isVisible()


def test_window_preprocess_undo_and_redo(window: MainWindow) -> None:
    """Pre-treatment edits are carried by the shared undo stack and widgets sync."""
    window.undo_stack.coalesce_ms = 0
    window.set_source(_source(30, 40))
    window._record_state()
    window.black_point_spin.setValue(25.0)
    window.bw_mixer_switch.setChecked(True)
    assert window.spec.black_point == pytest.approx(0.25)
    assert window.spec.bw_mixer == pytest.approx((0.30, 0.59, 0.11))
    assert window.undo() is True
    assert window.spec.bw_mixer is None
    assert window.bw_mixer_switch.isChecked() is False
    assert window.spec.black_point == pytest.approx(0.25)
    assert window.undo() is True
    assert window.spec.black_point == 0.0
    assert window.black_point_spin.value() == 0.0
    assert window.redo() is True
    assert window.spec.black_point == pytest.approx(0.25)
    assert window.black_point_spin.value() == pytest.approx(25.0)
    assert window.redo() is True
    assert window.spec.bw_mixer == pytest.approx((0.30, 0.59, 0.11))
    assert window.bw_mixer_switch.isChecked() is True


def test_window_preprocess_round_trip_through_preset_file(
    window: MainWindow, tmp_path: Path
) -> None:
    """UI settings survive preset -> JSON -> reload, syncing every preprocess control."""
    window.section_advanced.set_expanded(True)
    window.black_point_spin.setValue(20.0)
    window.white_point_spin.setValue(90.0)
    window.bw_mixer_switch.setChecked(True)
    window.bw_mixer_preset.setCurrentIndex(
        window.bw_mixer_preset.findData("Red filter")
    )
    combo = window.algorithm_panel.metric_combo
    combo.setCurrentIndex(combo.findData("lab2000"))
    window.lab_kl_spin.setValue(2.0)
    window.lab_kc_spin.setValue(0.5)
    window.lab_kh_spin.setValue(1.5)
    assert window.spec.black_point == pytest.approx(0.20)
    assert window.spec.white_point == pytest.approx(0.90)
    assert window.spec.bw_mixer == pytest.approx((0.70, 0.25, 0.05))
    assert window.spec.lab2000_weights == pytest.approx((2.0, 0.5, 1.5))

    payload = preset.to_json(window._current_preset())
    loaded_spec = preset.to_pipeline_spec(preset.from_json(payload))
    assert loaded_spec.black_point == pytest.approx(0.20)
    assert loaded_spec.white_point == pytest.approx(0.90)
    assert loaded_spec.bw_mixer == pytest.approx((0.70, 0.25, 0.05))
    assert loaded_spec.lab2000_weights == pytest.approx((2.0, 0.5, 1.5))

    window._reset_adjust("dither_adjust")
    combo.setCurrentIndex(combo.findData("srgb"))
    window.lab_kl_spin.setValue(1.0)
    window.lab_kc_spin.setValue(1.0)
    window.lab_kh_spin.setValue(1.0)
    assert window.spec.black_point == 0.0
    assert window.spec.bw_mixer is None
    assert window.spec.color_metric == "srgb"

    path = tmp_path / "preprocess.json"
    path.write_text(payload, encoding="utf-8")
    assert window._load_preset_path(path) is True
    assert window.spec.black_point == pytest.approx(0.20)
    assert window.spec.white_point == pytest.approx(0.90)
    assert window.spec.bw_mixer == pytest.approx((0.70, 0.25, 0.05))
    assert window.spec.lab2000_weights == pytest.approx((2.0, 0.5, 1.5))
    assert window.spec.color_metric == "lab2000"
    assert window.black_point_spin.value() == pytest.approx(20.0)
    assert window.white_point_spin.value() == pytest.approx(90.0)
    assert window.bw_mixer_switch.isChecked() is True
    assert window.bw_mixer_red.value() == pytest.approx(0.70)
    assert window.bw_mixer_green.value() == pytest.approx(0.25)
    assert window.bw_mixer_blue.value() == pytest.approx(0.05)
    assert window.lab_kl_spin.value() == pytest.approx(2.0)
    assert window.lab_weights_row.isVisible()


def test_window_svg_smart_uses_pipeline_reserved_params(
    window: MainWindow, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The plotter SVG path goes through pipeline.reserved_params for lab2000 weights."""
    window.set_source(_source(16, 16))
    seen: list[tuple[str, tuple[float, float, float]]] = []
    original = pipeline.reserved_params

    def spy(spec: PipelineSpec) -> dict[str, object]:
        seen.append((spec.color_metric, tuple(spec.lab2000_weights)))
        return original(spec)

    monkeypatch.setattr(pipeline, "reserved_params", spy)
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="bw"),
        pixel_size=4,
        renderer="plotter",
        renderer_style={"mode": "hatching", "background": "#ffffff"},
        color_metric="lab2000",
        lab2000_weights=(2.0, 1.0, 1.0),
    )
    target = tmp_path / "plotter.svg"
    written = window._export_svg_smart(
        spec,
        target,
        {"cell": 1, "background": None, "stroke_width": 1.0, "unit": "px", "vpype": False},
    )
    assert written == [target]
    assert target.is_file()
    assert seen and ("lab2000", (2.0, 1.0, 1.0)) in seen


# --- Crop & Resize integration ----------------------------------------------------


def test_window_crop_resize_undo_and_restore_original(
    window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Crop/resize updates the source and undo, while the original stays intact."""
    source = _source(60, 80)
    original = source.copy()
    window.set_source(source)
    assert window.source.shape == (60, 80, 3)
    assert window.original_source.shape == (60, 80, 3)

    def accept_crop(dialog: CropDialog) -> int:
        dialog.aspect_combo.setCurrentIndex(dialog.aspect_combo.findData("1:1"))
        dialog.width_spin.setValue(40)
        dialog.height_spin.setValue(40)
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(CropDialog, "exec", accept_crop)
    assert window.crop_resize_dialog() is True
    assert window.source.shape == (40, 40, 3)
    assert window.prepared_source.shape == (40, 40, 3)
    assert window.original_source.shape == (60, 80, 3)
    assert np.array_equal(window.original_source, original)
    assert window.stack.currentWidget() is window.canvas
    assert window.statusBar().currentMessage() == tr(
        "Cropped / resized to {width} x {height} px", width=40, height=40
    )

    assert window.undo() is True
    assert window.source.shape == (60, 80, 3)
    assert window.prepared_source.shape == (60, 80, 3)
    assert window.redo() is True
    assert window.source.shape == (40, 40, 3)
    assert window.restore_original_source() is True
    assert window.source.shape == (60, 80, 3)


def test_window_crop_resize_without_source_reports_cleanly(
    window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a loaded source the action refuses before opening the dialog."""
    assert window.crop_resize_dialog() is False
    assert window.statusBar().currentMessage() == tr("Load an image first.")

    window.set_source(_source(20, 30))

    def broken_apply(self: CropDialog, image: np.ndarray) -> np.ndarray:
        raise ValueError("bad crop")

    reports: list[str] = []
    monkeypatch.setattr(window, "report", reports.append)
    monkeypatch.setattr(CropDialog, "apply_to", broken_apply)
    monkeypatch.setattr(
        CropDialog, "exec", lambda self: QDialog.DialogCode.Accepted
    )
    assert window.crop_resize_dialog() is False
    assert window.source.shape == (20, 30, 3)
    assert reports == [
        tr("Crop / Resize failed: {error}", error="bad crop")
    ]


# --- ExportDialog bleed mode ------------------------------------------------------


def _dialog(kind: str, target: Path, settings: QSettings) -> ExportDialog:
    """Return a dialog set to kind with a continuous spec pointing at target."""
    dialog = ExportDialog(
        _pattern().astype(np.float32) / np.float32(255.0),
        PipelineSpec(algorithm_id=None, palette=None),
        settings=settings,
    )
    dialog.format_box.setCurrentIndex(ed.FORMATS.index(kind))
    dialog.path_edit.setText(str(target))
    return dialog


def test_export_dialog_bleed_mode_controls_and_request_propagation(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both pages start on Edge, offer Mirror and carry bleed_mode into writers."""
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    dialog = ExportDialog(
        _pattern().astype(np.float32) / np.float32(255.0),
        PipelineSpec(algorithm_id=None, palette=None),
        settings=settings,
    )
    try:
        for combo in (dialog.bleed_mode, dialog.riso_bleed_mode):
            assert [combo.itemData(i) for i in range(combo.count())] == [
                "edge",
                "mirror",
            ]
            assert combo.currentData() == "edge"
        dialog.format_box.setCurrentIndex(ed.FORMATS.index("print"))
        dialog.bleed_mode.setCurrentIndex(dialog.bleed_mode.findData("mirror"))
        request = dialog._capture_request()
        assert request.bleed_mode == "mirror"
        assert request.riso_bleed_mode == "edge"

        dialog.format_box.setCurrentIndex(ed.FORMATS.index("riso"))
        dialog.riso_bleed_mode.setCurrentIndex(
            dialog.riso_bleed_mode.findData("mirror")
        )
        request = dialog._capture_request()
        assert request.riso_bleed_mode == "mirror"
        assert request.bleed_mode == "edge"

        captured: dict[str, dict[str, object]] = {}

        def fake_print(image: object, target: Path, **kwargs: object) -> list[Path]:
            captured["print"] = kwargs
            return [Path(target)]

        def fake_riso(image: object, target: Path, **kwargs: object) -> list[Path]:
            captured["riso"] = kwargs
            return [Path(target)]

        monkeypatch.setattr(ed, "write_print", fake_print)
        monkeypatch.setattr(ed, "write_riso", fake_riso)

        dialog.format_box.setCurrentIndex(ed.FORMATS.index("print"))
        print_target = tmp_path / "plate.png"
        dialog.path_edit.setText(str(print_target))
        dialog.bleed_mode.setCurrentIndex(dialog.bleed_mode.findData("mirror"))
        dialog.export_now()
        assert captured["print"]["bleed_mode"] == "mirror"

        dialog.format_box.setCurrentIndex(ed.FORMATS.index("riso"))
        riso_target = tmp_path / "plate.pdf"
        dialog.path_edit.setText(str(riso_target))
        dialog.riso_bleed_mode.setCurrentIndex(
            dialog.riso_bleed_mode.findData("mirror")
        )
        dialog.export_now()
        assert captured["riso"]["bleed_mode"] == "mirror"
    finally:
        dialog.deleteLater()


def test_print_export_mirror_bleed_reaches_the_png(
    qapp: QApplication, tmp_path: Path
) -> None:
    """Choosing Mirror on the Print page reflects the bleed ring of the written PNG."""
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    image8 = _pattern()
    results: dict[str, np.ndarray] = {}
    for mode in ("edge", "mirror"):
        dialog = _dialog("print", tmp_path / f"{mode}.png", settings)
        try:
            dialog.dpi.setValue(25)
            dialog.bleed.setValue(3.0)
            dialog.bleed_mode.setCurrentIndex(dialog.bleed_mode.findData(mode))
            dialog.export_now()
        finally:
            dialog.deleteLater()
        with PILImage.open(tmp_path / f"{mode}.png") as handle:
            results[mode] = np.asarray(handle)
    assert results["edge"].shape == (16, 16, 3)
    assert results["mirror"].shape == (16, 16, 3)
    assert results["edge"][0, 0].tolist() == image8[0, 0].tolist()
    assert results["mirror"][0, 0].tolist() == image8[3, 3].tolist()
    assert np.array_equal(
        results["edge"][3:13, 3:13], results["mirror"][3:13, 3:13]
    )
    assert not np.array_equal(results["edge"], results["mirror"])


def test_riso_export_mirror_bleed_reaches_the_preview(
    qapp: QApplication, tmp_path: Path
) -> None:
    """Choosing Mirror on the Risograph page reflects the preview bleed ring."""
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    previews: dict[str, np.ndarray] = {}
    for mode in ("edge", "mirror"):
        dialog = _dialog("riso", tmp_path / f"{mode}.pdf", settings)
        try:
            dialog.riso_dpi.setValue(25)
            dialog.riso_bleed.setValue(3.0)
            dialog.riso_bleed_mode.setCurrentIndex(
                dialog.riso_bleed_mode.findData(mode)
            )
            dialog.riso_pdf.setChecked(False)
            dialog.riso_plates.setChecked(False)
            dialog.riso_preview.setChecked(True)
            written = dialog.export_now()
            assert written
            preview_path = next(
                path for path in written if path.name.endswith("_overprint.png")
            )
        finally:
            dialog.deleteLater()
        with PILImage.open(preview_path) as handle:
            previews[mode] = np.asarray(handle)
    assert previews["edge"].shape == (16, 16, 3)
    assert previews["mirror"].shape == (16, 16, 3)
    assert np.array_equal(
        previews["edge"][3:13, 3:13], previews["mirror"][3:13, 3:13]
    )
    assert not np.array_equal(previews["edge"], previews["mirror"])


# --- i18n -------------------------------------------------------------------------


def test_new_preprocess_and_crop_keys_exist_in_both_catalogues() -> None:
    """Every P0.5 key is an English identity and has a clean French translation."""
    english = json.loads((CATALOGUE_DIR / "en.json").read_text(encoding="utf-8"))
    french = json.loads((CATALOGUE_DIR / "fr.json").read_text(encoding="utf-8"))
    keys = {
        "Black point",
        "White point",
        "B&W channel mixer",
        "Neutral",
        "Red filter",
        "Green filter",
        "Blue filter",
        "High contrast",
        "Red",
        "Green",
        "Blue",
        "LAB 2000 weights",
        "kL",
        "kC",
        "kH",
        "Crop / Resize",
        "Crop / Resize…",
        "Aspect ratio",
        "Keep aspect ratio",
        "Resample",
        "Lanczos",
        "Nearest",
        "Bleed mode",
        "Edge",
        EMPTY_TEXT,
    }
    assert keys <= set(english) and keys <= set(french)
    for key in keys:
        assert english[key] == key
        assert french[key]
    forbidden = ("dithering", "algorithm", "strength", "density", "before", "after")
    for key in keys:
        words = french[key].lower().split()
        for word in forbidden:
            assert word not in words, (key, word)
    for text in (english, french):
        for key, value in text.items():
            assert "\u2013" not in key and "\u2013" not in value
            assert "\u2014" not in key and "\u2014" not in value


# --- Lot P0.5 review: output cap, mask reset, bake lock, RGBA crop, page lifecycle --


def test_crop_dialog_caps_output_side_and_window_refuses_oversize_crop(
    qapp: QApplication, window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The output side is capped at MAX_SOURCE_SIDE and an oversize result is refused."""
    assert MAX_OUTPUT_SIDE == MAX_SOURCE_SIDE
    dialog = CropDialog(_source(60, 80))
    try:
        assert dialog.width_spin.maximum() == MAX_SOURCE_SIDE
        assert dialog.height_spin.maximum() == MAX_SOURCE_SIDE
        dialog.width_spin.setValue(MAX_SOURCE_SIDE + 5000)
        assert dialog.width_spin.value() == MAX_SOURCE_SIDE
    finally:
        dialog.deleteLater()

    assert oversize_message((MAX_SOURCE_SIDE, 10, 3)) is None
    refused = oversize_message((MAX_SOURCE_SIDE + 1, 10, 3))
    assert refused is not None and str(MAX_SOURCE_SIDE) in refused

    window.set_source(_source(20, 30))
    reports: list[str] = []
    monkeypatch.setattr(window, "report", reports.append)
    monkeypatch.setattr(CropDialog, "exec", lambda self: QDialog.DialogCode.Accepted)

    def huge_apply(self: CropDialog, image: np.ndarray) -> np.ndarray:
        return np.zeros((MAX_SOURCE_SIDE + 1, 4, 3), dtype=np.float32)

    monkeypatch.setattr(CropDialog, "apply_to", huge_apply)
    assert window.crop_resize_dialog() is False
    assert window.source.shape == (20, 30, 3)
    assert len(reports) == 1 and str(MAX_SOURCE_SIDE) in reports[0]


def test_window_crop_resize_clears_masks_and_detaches_slots_on_geometry_change(
    window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A geometry-changing crop empties the masks; undo restores them exactly."""
    window.set_source(_source(60, 80))
    plane = np.zeros((60, 80), dtype=np.float32)
    plane[:30] = 1.0
    window._set_mask_planes({"m1": plane})
    window.effect_stack.add("posterize", mask_id="m1")
    assert window.mask_panel.mask_ids() == ["m1"]
    assert window.effect_stack.slots()[0].mask_id == "m1"

    def accept_crop(dialog: CropDialog) -> int:
        dialog.aspect_combo.setCurrentIndex(dialog.aspect_combo.findData("1:1"))
        dialog.width_spin.setValue(40)
        dialog.height_spin.setValue(40)
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(CropDialog, "exec", accept_crop)
    assert window.crop_resize_dialog() is True
    assert window.source.shape == (40, 40, 3)
    assert window.mask_panel.planes() == {}
    assert window.effect_stack.slots()[0].mask_id is None

    assert window.undo() is True
    assert window.source.shape == (60, 80, 3)
    assert window.mask_panel.mask_ids() == ["m1"]
    assert window.effect_stack.slots()[0].mask_id == "m1"


def test_window_crop_resize_blocked_while_baking(
    window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """During an async bake the action is disabled and the dialog refuses to open."""
    assert window.source is None
    assert window.actions["crop_resize"].isEnabled() is False
    window.set_source(_source(30, 40))
    assert window.actions["crop_resize"].isEnabled() is True

    window._baking = True
    window._update_bake_actions()
    assert window.actions["crop_resize"].isEnabled() is False

    def forbidden_exec(self: CropDialog) -> int:
        raise AssertionError("the crop dialog must not open during a bake")

    monkeypatch.setattr(CropDialog, "exec", forbidden_exec)
    assert window.crop_resize_dialog() is False
    assert window.source.shape == (30, 40, 3)

    window._baking = False
    window._update_bake_actions()
    assert window.actions["crop_resize"].isEnabled() is True


def test_window_crop_resize_rgba_keeps_alpha_original_and_undo(
    window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An RGBA source crops with its alpha intact; original and undo stay exact."""
    source = _source(60, 80, channels=4)
    original = source.copy()
    window.set_source(source)
    assert window.source.shape == (60, 80, 4)

    def accept_crop(dialog: CropDialog) -> int:
        dialog.aspect_combo.setCurrentIndex(dialog.aspect_combo.findData("1:1"))
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(CropDialog, "exec", accept_crop)
    assert window.crop_resize_dialog() is True
    # 1:1 on 80x60 centers a 60x60 window (x0 = 10) and no resize happens.
    assert window.source.shape == (60, 60, 4)
    assert window.prepared_source.shape == (60, 60, 4)
    assert np.array_equal(window.source, source[0:60, 10:70, :])
    assert np.array_equal(window.source[:, :, 3], source[0:60, 10:70, 3])
    assert window.original_source.shape == (60, 80, 4)
    assert np.array_equal(window.original_source, original)

    assert window.undo() is True
    assert window.source.shape == (60, 80, 4)
    assert np.array_equal(window.source, original)


def test_preprocess_spins_commit_on_release_and_bleed_mode_follows_bleed_value(
    qapp: QApplication, window: MainWindow, tmp_path: Path
) -> None:
    """Spinboxes commit on editing finished; bleed combos enable only above 0 mm."""
    for spin in (
        window.black_point_spin,
        window.white_point_spin,
        window.bw_mixer_red,
        window.bw_mixer_green,
        window.bw_mixer_blue,
        window.lab_kl_spin,
        window.lab_kc_spin,
        window.lab_kh_spin,
    ):
        assert spin.keyboardTracking() is False

    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    dialog = ExportDialog(
        _pattern().astype(np.float32) / np.float32(255.0),
        PipelineSpec(algorithm_id=None, palette=None),
        settings=settings,
    )
    try:
        assert dialog.bleed_mode.isEnabled() is False
        assert dialog.riso_bleed_mode.isEnabled() is False
        dialog.bleed.setValue(2.0)
        assert dialog.bleed_mode.isEnabled() is True
        dialog.bleed.setValue(0.0)
        assert dialog.bleed_mode.isEnabled() is False
        dialog.riso_bleed.setValue(1.5)
        assert dialog.riso_bleed_mode.isEnabled() is True
        dialog.riso_bleed.setValue(0.0)
        assert dialog.riso_bleed_mode.isEnabled() is False
        # a mode chosen while disabled still reaches the export request
        dialog.format_box.setCurrentIndex(ed.FORMATS.index("print"))
        dialog.bleed_mode.setCurrentIndex(dialog.bleed_mode.findData("mirror"))
        assert dialog._capture_request().bleed_mode == "mirror"
    finally:
        dialog.deleteLater()


def test_glitch_export_dialog_survives_bleed_pages_removed_by_delete_later(
    qapp: QApplication, tmp_path: Path
) -> None:
    """Once deleteLater() removed the print/riso pages, the dialog still exports."""
    from lattice.modes.glitch.export_actions import GlitchExportDialog

    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    image = _source(16, 16)
    rgb8 = (np.clip(image, 0.0, 1.0) * np.float32(255.0)).astype(np.uint8)
    dialog = GlitchExportDialog(
        image,
        PipelineSpec(),
        render_full=lambda _spec: rgb8,
        settings=settings,
        loop_frames=lambda count, axis, step: [rgb8] * count,
    )
    QApplication.processEvents()
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QApplication.processEvents()
    with pytest.raises(RuntimeError):
        dialog.bleed_mode.isEnabled()
    with pytest.raises(RuntimeError):
        dialog.riso_bleed_mode.isEnabled()
    # the bleed-mode slots swallow the deleted widgets instead of crashing
    dialog._update_bleed_mode_enabled()
    dialog._update_riso_bleed_mode_enabled()
    target = tmp_path / "glitch.png"
    dialog.format_box.setCurrentIndex(dialog.format_box.findData("png"))
    dialog.path_edit.setText(str(target))
    assert dialog.export_now() == [target]
    assert target.is_file()
    dialog.deleteLater()
    QApplication.processEvents()
