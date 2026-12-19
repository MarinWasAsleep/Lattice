"""Tests for Risograph spot-colour separation, trapping, overprint, UI and CLI."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path  # noqa: E402

import numpy as np  # noqa: E402
import pytest  # noqa: E402
from PIL import Image as PILImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from lattice import riso as riso_mod  # noqa: E402
from lattice.cli import main as top_cli_main  # noqa: E402
from lattice.modes.dither.cli import (  # noqa: E402
    EXIT_INPUT,
    EXIT_OK,
    EXIT_USAGE,
)
from lattice.modes.dither.cli import (  # noqa: E402
    main as dither_cli_main,
)
from lattice.pipeline import PipelineSpec  # noqa: E402
from lattice.riso import (  # noqa: E402
    DEFAULT_MAX_INKS,
    MAX_INKS_LIMIT,
    RISO_INKS,
    SpotPlate,
    _dilate_2d,
    export_riso,
    nearest_riso_ink_name,
    preview_overprint,
    separate_spot_plates,
)
from lattice.ui import export_dialog as ed  # noqa: E402
from lattice.ui.export_dialog import ExportDialog, ExportError  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
PRESET_BW = ROOT / "presets" / "01_gameboy.json"

YELLOW = RISO_INKS["yellow"]
PINK = RISO_INKS["fluorescent_pink"]
BLUE = RISO_INKS["blue"]
BLACK = RISO_INKS["black"]
WHITE = (255, 255, 255)
CREAM = (247, 244, 234)
KRAFT = (215, 190, 154)


def _count_pdf_pages(pdf_path: Path) -> int:
    """Count PDF page objects directly from the raw PDF bytes and check header."""
    raw = pdf_path.read_bytes()
    assert raw.startswith(b"%PDF-")
    # Match `/Type /Page` not followed by `s` (to exclude `/Type /Pages`).
    return len(re.findall(rb"/Type\s*/Page(?![a-zA-Z])", raw))


def _four_band_image(height: int = 24, width: int = 40) -> np.ndarray:
    """Return an image with white paper plus yellow, pink, blue and black vertical bands."""
    img = np.full((height, width, 3), WHITE, dtype=np.uint8)
    img[:, 0:8] = YELLOW
    img[:, 8:16] = PINK
    img[:, 16:24] = BLUE
    img[:, 24:32] = BLACK
    # Columns 32:40 remain white paper.
    return img


def _two_ink_adjacent(height: int = 20, width: int = 30) -> np.ndarray:
    """Return an image with white paper | yellow | black horizontal bands."""
    img = np.full((height, width, 3), WHITE, dtype=np.uint8)
    # Columns 0..9: white paper, 10..19: yellow, 20..29: black.
    img[:, 10:20] = YELLOW
    img[:, 20:30] = BLACK
    return img


class FakeSettings:
    """In-memory QSettings stand-in."""

    store: dict[str, object] = {}

    def __init__(self, organisation: str = "LatticeTest", application: str = "LatticeTest") -> None:
        self._prefix = f"{organisation}/{application}/"

    def value(self, key: str, default: object = None) -> object:
        return FakeSettings.store.get(self._prefix + key, default)

    def setValue(self, key: str, value: object) -> None:
        FakeSettings.store[self._prefix + key] = value


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        app = QApplication([])
    return app


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch) -> type[FakeSettings]:
    FakeSettings.store.clear()
    monkeypatch.setattr(ed, "QSettings", FakeSettings)
    return FakeSettings


def test_riso_catalogue_exact_ink_names() -> None:
    """Every ink in RISO_INKS maps back to its own canonical name."""
    assert len(RISO_INKS) >= 20
    for name, rgb in RISO_INKS.items():
        assert nearest_riso_ink_name(rgb) == name


def test_separate_two_three_four_colours_and_print_order() -> None:
    """Plates exclude paper and are ordered from lightest to darkest ink."""
    four = _four_band_image()
    plates_4 = separate_spot_plates(four, paper_color="#FFFFFF")
    assert len(plates_4) == 4
    assert [p.name for p in plates_4] == ["yellow", "fluorescent_pink", "blue", "black"]
    assert [p.index for p in plates_4] == [1, 2, 3, 4]
    # SpotPlate uses identity equality (eq=False) and does not raise on ndarray comparison.
    assert (plates_4[0] == plates_4[1]) is False
    assert (plates_4[0] == plates_4[0]) is True

    for plate in plates_4:
        assert plate.mask.dtype == np.uint8
        assert set(np.unique(plate.mask).tolist()).issubset({0, 255})
        assert plate.coverage == pytest.approx(8 / 40, abs=1e-6)

    # Disjoint partition at trapping_px=0.
    total_ink = sum((p.mask > 0).astype(np.int32) for p in plates_4)
    assert int(total_ink.max()) == 1
    assert int(total_ink[:, 32:40].sum()) == 0

    # 3-ink image (drop black -> replace with paper).
    three = four.copy()
    three[:, 24:32] = WHITE
    plates_3 = separate_spot_plates(three, paper_color="#FFFFFF")
    assert [p.name for p in plates_3] == ["yellow", "fluorescent_pink", "blue"]

    # 2-ink image.
    two = _two_ink_adjacent()
    plates_2 = separate_spot_plates(two, paper_color="#FFFFFF")
    assert [p.name for p in plates_2] == ["yellow", "black"]


def test_two_inks_with_same_nearest_riso_name_are_disambiguated(tmp_path: Path) -> None:
    """Two distinct shades mapping to the same Riso ink receive unique names and files."""
    img = np.full((12, 30, 3), WHITE, dtype=np.uint8)
    img[:, 0:10] = (0, 120, 191)  # exact blue
    img[:, 10:20] = (10, 130, 200)  # lighter shade also nearest blue
    plates = separate_spot_plates(img, paper_color="#FFFFFF")
    assert len(plates) == 2
    assert [p.name for p in plates] == ["blue", "blue_2"]
    res = export_riso(img, tmp_path / "blues.pdf")
    assert [p.name for p in res.plate_paths] == [
        "blues_plate_01_blue.png",
        "blues_plate_02_blue_2.png",
    ]


def test_paper_exclusion_pure_white_on_tinted_paper_and_include_paper(tmp_path: Path) -> None:
    """On tinted paper (Cream, Kraft), both paper_color and pure white are excluded by default."""
    img = np.full((10, 20, 3), (254, 254, 254), dtype=np.uint8)  # dist ~ 1.73/255 <= 4/255
    img[:, 10:20] = BLUE
    plates = separate_spot_plates(img, paper_color="#FFFFFF")
    assert len(plates) == 1
    assert plates[0].name == "blue"

    plates_with_paper = separate_spot_plates(img, paper_color="#FFFFFF", include_paper=True)
    assert len(plates_with_paper) == 2

    # White background artwork printed onto Kraft stock: no spurious white plate by default.
    kraft_art = np.full((12, 24, 3), WHITE, dtype=np.uint8)
    kraft_art[:, 12:24] = BLUE
    res_kraft = export_riso(kraft_art, tmp_path / "kraft.pdf", paper_color="#D7BE9A")
    assert len(res_kraft.plates) == 1
    assert res_kraft.plates[0].name == "blue"
    assert res_kraft.preview_path is not None
    with PILImage.open(res_kraft.preview_path) as handle:
        preview = np.asarray(handle)
    assert tuple(int(c) for c in preview[0, 0]) == KRAFT

    # Explicit include_paper=True keeps the white plate (e.g. for a white Riso drum).
    res_kraft_white = export_riso(
        kraft_art, tmp_path / "kraft_white.pdf", paper_color="#D7BE9A", include_paper=True
    )
    assert len(res_kraft_white.plates) == 2

    # Cream pixels themselves are also excluded on Cream paper.
    cream_img = np.full((10, 20, 3), CREAM, dtype=np.uint8)
    cream_img[:, 10:20] = BLUE
    cream_plates = separate_spot_plates(cream_img, paper_color="#F7F4EA")
    assert len(cream_plates) == 1
    assert cream_plates[0].name == "blue"


def test_continuous_tone_image_bounded_by_max_inks_and_no_empty_plates(tmp_path: Path) -> None:
    """A 100x100 continuous gradient with thousands of colours is safely bounded by max_inks."""
    yy, xx = np.mgrid[0:100, 0:100]
    grad = np.stack(
        [
            (xx * 2 + yy // 2) % 250,
            (yy * 2 + xx // 3) % 250,
            ((xx + yy) * 3) % 250,
        ],
        axis=-1,
    ).astype(np.uint8)
    unique_count = len(np.unique(grad.reshape(-1, 3), axis=0))
    assert unique_count > 3000

    # Default max_inks (and explicit None) both cap at DEFAULT_MAX_INKS (8).
    plates_default = separate_spot_plates(grad, paper_color="#FFFFFF")
    assert 1 <= len(plates_default) <= DEFAULT_MAX_INKS
    assert all(p.coverage > 0.0 for p in plates_default)

    plates_none = separate_spot_plates(grad, paper_color="#FFFFFF", max_inks=None)
    assert 1 <= len(plates_none) <= DEFAULT_MAX_INKS
    assert all(p.coverage > 0.0 for p in plates_none)

    # Tight cap max_inks=4 produces <= 4 non-empty plates covering every pixel.
    plates_4 = separate_spot_plates(grad, paper_color="#FFFFFF", max_inks=4)
    assert 1 <= len(plates_4) <= 4
    assert all(p.coverage > 0.0 for p in plates_4)
    union = np.any([p.mask > 0 for p in plates_4], axis=0)
    assert bool(union.all())

    # PDF export on continuous image has exact non-empty page count and zero JPEG compression.
    res = export_riso(grad, tmp_path / "grad.pdf", max_inks=4)
    assert res.pdf_path is not None
    assert _count_pdf_pages(res.pdf_path) == len(res.plates)
    assert b"/DCTDecode" not in res.pdf_path.read_bytes()


def test_dilate_2d_edge_cases() -> None:
    """_dilate_2d handles 1x1, 1x5 and border pixels cleanly without out-of-bounds issues."""
    one = np.array([[255]], dtype=np.uint8)
    assert np.array_equal(_dilate_2d(one, 0), one)
    assert np.array_equal(_dilate_2d(one, 2), one)
    zero = np.array([[0]], dtype=np.uint8)
    assert np.array_equal(_dilate_2d(zero, 2), zero)

    row = np.array([[0, 0, 255, 0, 0]], dtype=np.uint8)
    assert np.array_equal(_dilate_2d(row, 1), np.array([[0, 255, 255, 255, 0]], dtype=np.uint8))
    assert np.array_equal(_dilate_2d(row, 2), np.array([[255, 255, 255, 255, 255]], dtype=np.uint8))

    corner = np.zeros((4, 4), dtype=np.uint8)
    corner[0, 0] = 255
    dilated = _dilate_2d(corner, 1)
    expected = np.zeros((4, 4), dtype=np.uint8)
    expected[0:2, 0:2] = 255
    assert np.array_equal(dilated, expected)


def test_trapping_expands_lighter_ink_into_darker_only() -> None:
    """Trapping dilates lighter plates into adjacent darker plates without changing darkest."""
    img = _two_ink_adjacent(height=20, width=30)
    # Columns 0..9: paper, 10..19: yellow, 20..29: black.
    plates_0 = separate_spot_plates(img, paper_color="#FFFFFF", trapping_px=0)
    plates_2 = separate_spot_plates(img, paper_color="#FFFFFF", trapping_px=2)

    yellow_0, black_0 = plates_0
    yellow_2, black_2 = plates_2

    # Darkest plate is strictly unchanged.
    assert np.array_equal(black_0.mask, black_2.mask)
    assert black_2.coverage == black_0.coverage

    # Overlap between yellow and black: 0 at trapping=0, exactly 2 columns at trapping=2.
    overlap_0 = int(np.count_nonzero((yellow_0.mask > 0) & (black_0.mask > 0)))
    overlap_2 = int(np.count_nonzero((yellow_2.mask > 0) & (black_2.mask > 0)))
    assert overlap_0 == 0
    assert overlap_2 == 2 * 20

    # Yellow must NOT bleed leftwards into blank white paper (columns 0..9).
    assert int(np.count_nonzero(yellow_2.mask[:, 0:10])) == 0
    # Yellow expanded strictly into columns 20..21 of black, not column 22.
    assert bool((yellow_2.mask[:, 20:22] == 255).all())
    assert int(np.count_nonzero(yellow_2.mask[:, 22:30])) == 0
    assert yellow_2.coverage > yellow_0.coverage


def test_overprint_yellow_plus_blue_yields_green_and_respects_paper() -> None:
    """Multiplicative overprint blends yellow + blue to green and preserves tinted paper."""
    h, w = 12, 12
    yellow_mask = np.zeros((h, w), dtype=np.uint8)
    blue_mask = np.zeros((h, w), dtype=np.uint8)
    # Left half: yellow only; center overlap (cols 4..7): yellow + blue; right (cols 8..11): paper.
    yellow_mask[:, 0:8] = 255
    blue_mask[:, 4:8] = 255

    plates = [
        SpotPlate(1, "yellow", "#FFE800", YELLOW, 8 / 12, yellow_mask),
        SpotPlate(2, "blue", "#0078BF", BLUE, 4 / 12, blue_mask),
    ]
    preview = preview_overprint(plates, paper_color="#F7F4EA", ink_opacity=0.85)
    assert preview.shape == (h, w, 3)
    assert preview.dtype == np.uint8

    # Unprinted region matches cream paper exactly.
    assert tuple(int(c) for c in preview[0, 10]) == CREAM

    # Overlap region (yellow + blue) is distinctly green: G > R and G > B.
    r, g, b = (int(c) for c in preview[0, 5])
    assert g > r + 40
    assert g > b + 40

    # Opacity 0 returns pure paper everywhere.
    zero_op = preview_overprint(plates, paper_color="#D7BE9A", ink_opacity=0.0)
    assert np.all(zero_op == np.array(KRAFT, dtype=np.uint8))


def test_export_riso_lossless_pdf_plates_preview_and_stencil_inversion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full export writes lossless multipage PDF (no DCTDecode), PNG plates and preview."""
    img = _four_band_image(height=24, width=40)
    target = tmp_path / "poster.pdf"
    res = export_riso(
        img,
        target,
        dpi=300,
        paper_color="#FFFFFF",
        trapping_px=1,
        ink_opacity=0.85,
    )
    assert res.pdf_path == target
    assert target.is_file()
    pdf_bytes = target.read_bytes()
    assert b"/DCTDecode" not in pdf_bytes
    assert _count_pdf_pages(target) == 4
    assert len(res.plate_paths) == 4
    assert res.preview_path == tmp_path / "poster_overprint.png"
    assert res.preview_path.is_file()
    assert res.written == [target, *res.plate_paths, res.preview_path]

    # Verify plate naming, mode L, DPI metadata and inverted stencil convention (0 = ink).
    assert [p.name for p in res.plate_paths] == [
        "poster_plate_01_yellow.png",
        "poster_plate_02_fluorescent_pink.png",
        "poster_plate_03_blue.png",
        "poster_plate_04_black.png",
    ]
    for plate_path in res.plate_paths:
        with PILImage.open(plate_path) as handle:
            assert handle.mode == "L"
            assert handle.size == (40, 24)
            assert handle.info["dpi"][0] == pytest.approx(300, abs=0.05)
            arr = np.asarray(handle)
        assert int(arr[:, 32:40].min()) == 255
        assert int(arr.min()) == 0

    # Also test the non-libtiff indexed mode P fallback: still lossless (no DCTDecode).
    monkeypatch.setattr(riso_mod.PILFeatures, "check", lambda _feature: False)
    fallback_pdf = tmp_path / "fallback.pdf"
    res_fallback = export_riso(
        img,
        fallback_pdf,
        dpi=150,
        pdf=True,
        png_plates=True,
        preview=False,
        invert_stencil=False,
    )
    assert res_fallback.pdf_path == fallback_pdf
    assert b"/DCTDecode" not in fallback_pdf.read_bytes()
    assert _count_pdf_pages(fallback_pdf) == 4
    assert res_fallback.preview_path is None
    with PILImage.open(res_fallback.plate_paths[0]) as handle:
        arr = np.asarray(handle)
        assert handle.info["dpi"][0] == pytest.approx(150, abs=0.05)
    assert int(arr[:, 32:40].max()) == 0
    assert int(arr[:, 0:8].min()) == 255


def test_export_riso_bleed_and_crop_marks_on_plates_and_preview(tmp_path: Path) -> None:
    """Bleed and crop marks are consistently applied to every plate AND the overprint preview."""
    img = _two_ink_adjacent(height=20, width=30)
    dpi = 300
    bleed_mm = 3.0
    bleed_px = int(round(bleed_mm / 25.4 * dpi))  # 35
    margin_px = int(round(3.0 / 25.4 * dpi))  # 35
    expected_w = 30 + 2 * bleed_px + 2 * margin_px
    expected_h = 20 + 2 * bleed_px + 2 * margin_px

    res = export_riso(
        img,
        tmp_path / "print.pdf",
        dpi=dpi,
        bleed_mm=bleed_mm,
        crop_marks=True,
        paper_color="#FFFFFF",
    )
    assert res.pdf_path is not None
    assert _count_pdf_pages(res.pdf_path) == 2
    assert b"/DCTDecode" not in res.pdf_path.read_bytes()

    for plate_path in res.plate_paths:
        with PILImage.open(plate_path) as handle:
            assert handle.mode == "L"
            assert handle.size == (expected_w, expected_h)
            arr = np.asarray(handle)
        assert int(arr[0, 0]) == 255
        assert int(arr[margin_px + bleed_px, 0]) == 0

    assert res.preview_path is not None
    with PILImage.open(res.preview_path) as handle:
        assert handle.mode == "RGBA"
        assert handle.size == (expected_w, expected_h)
        assert handle.info["dpi"][0] == pytest.approx(dpi, abs=0.05)
        rgba = np.asarray(handle)
    assert int(rgba[0, 0, 3]) == 0
    assert rgba[margin_px + bleed_px, 0].tolist() == [0, 0, 0, 255]


def test_export_riso_solid_paper_image_handles_zero_plates_cleanly(tmp_path: Path) -> None:
    """An image matching paper_color everywhere yields 0 plates and never crashes."""
    blank = np.full((16, 16, 3), CREAM, dtype=np.uint8)
    res = export_riso(blank, tmp_path / "empty.pdf", paper_color="#F7F4EA")
    assert res.plates == []
    assert res.pdf_path is None
    assert res.plate_paths == []
    assert res.preview_path == tmp_path / "empty_overprint.png"
    assert res.written == [res.preview_path]
    with PILImage.open(res.preview_path) as handle:
        arr = np.asarray(handle)
    assert np.all(arr == np.array(CREAM, dtype=np.uint8))

    res_none = export_riso(blank, tmp_path / "none.pdf", paper_color="#F7F4EA", preview=False)
    assert res_none.written == []
    assert res_none.plates == []


def test_export_riso_validation_errors(tmp_path: Path) -> None:
    """Invalid parameters raise ValueError before writing anything."""
    img = _two_ink_adjacent()
    with pytest.raises(ValueError, match="expected an"):
        export_riso(np.zeros((8, 8), dtype=np.uint8), tmp_path / "a.pdf")
    with pytest.raises(ValueError, match="empty"):
        export_riso(np.zeros((0, 8, 3), dtype=np.uint8), tmp_path / "a.pdf")
    with pytest.raises(ValueError, match="dpi"):
        export_riso(img, tmp_path / "a.pdf", dpi=0)
    with pytest.raises(ValueError, match="bleed_mm"):
        export_riso(img, tmp_path / "a.pdf", bleed_mm=-1.0)
    with pytest.raises(ValueError, match="trapping_px"):
        export_riso(img, tmp_path / "a.pdf", trapping_px=-1)
    with pytest.raises(ValueError, match="hex colour"):
        export_riso(img, tmp_path / "a.pdf", paper_color="not-a-color")
    with pytest.raises(ValueError, match="ink_opacity"):
        export_riso(img, tmp_path / "a.pdf", ink_opacity=1.5)
    with pytest.raises(ValueError, match="max_inks"):
        export_riso(img, tmp_path / "a.pdf", max_inks=0)
    with pytest.raises(ValueError, match="max_inks"):
        export_riso(img, tmp_path / "a.pdf", max_inks=MAX_INKS_LIMIT + 1)
    with pytest.raises(ValueError, match="at least one output"):
        export_riso(img, tmp_path / "a.pdf", pdf=False, png_plates=False, preview=False)


def test_export_dialog_riso_mode(qapp, settings, tmp_path: Path) -> None:
    """ExportDialog exposes Risograph (Spot) options and writes PDF, plates and preview."""
    img = _four_band_image(height=16, width=40)
    source = img.astype(np.float32) / 255.0
    target = tmp_path / "zine.pdf"
    dialog = ExportDialog(source, PipelineSpec(), render_full=lambda _spec: img)
    assert "riso" in ed.FORMATS
    dialog.format_box.setCurrentIndex(ed.FORMATS.index("riso"))
    assert dialog.riso_dpi.value() == 300
    assert dialog.riso_bleed.value() == 0.0
    assert dialog.riso_crop_marks.isChecked() is False
    assert dialog.riso_paper.text() == "#FFFFFF"
    assert dialog.riso_max_inks.value() == DEFAULT_MAX_INKS
    assert dialog.riso_max_inks.minimum() == 1
    assert dialog.riso_max_inks.maximum() == MAX_INKS_LIMIT
    assert dialog.riso_trapping.value() == 0
    assert dialog.riso_opacity.value() == pytest.approx(0.85, abs=1e-6)
    assert dialog.riso_pdf.isChecked() is True
    assert dialog.riso_plates.isChecked() is True
    assert dialog.riso_preview.isChecked() is True

    # Test paper preset selection and custom hex editing.
    dialog.riso_paper_preset.setCurrentIndex(1)  # Cream (#F7F4EA)
    assert dialog.riso_paper.text() == "#F7F4EA"
    dialog.riso_paper.setText("#FFFFFF")
    dialog.riso_paper.textEdited.emit("#FFFFFF")
    assert dialog.riso_paper_preset.currentIndex() == 0

    dialog.riso_max_inks.setValue(4)
    dialog.riso_trapping.setValue(2)
    dialog.riso_crop_marks.setChecked(True)
    dialog.path_edit.setText(str(target))
    written = dialog.export_now()

    assert target in written
    assert _count_pdf_pages(target) == 4
    assert b"/DCTDecode" not in target.read_bytes()
    assert (tmp_path / "zine_overprint.png") in written
    assert len(written) == 6  # 1 PDF + 4 PNG plates + 1 overprint preview
    assert "zine.pdf" in dialog.report.text()
    dialog.deleteLater()


def test_export_dialog_riso_validates_before_full_render(qapp, settings, tmp_path: Path) -> None:
    """Invalid custom hex or no outputs checked raises ExportError BEFORE calling render_full."""
    img = _two_ink_adjacent()
    source = img.astype(np.float32) / 255.0
    render_calls = 0

    def counting_render(_spec: PipelineSpec) -> np.ndarray:
        nonlocal render_calls
        render_calls += 1
        return img

    dialog = ExportDialog(source, PipelineSpec(), render_full=counting_render)
    dialog.format_box.setCurrentIndex(ed.FORMATS.index("riso"))
    dialog.path_edit.setText(str(tmp_path / "out.pdf"))

    # Empty custom hex must fail before render, not silently fall back to white.
    dialog.riso_paper.setText("   ")
    with pytest.raises(ExportError):
        dialog.export_now()
    assert render_calls == 0

    # Invalid custom hex must fail before render.
    dialog.riso_paper.setText("#GGGGGG")
    with pytest.raises(ExportError):
        dialog.export_now()
    assert render_calls == 0

    # Valid hex but zero outputs selected must fail before render.
    dialog.riso_paper.setText("#FFFFFF")
    dialog.riso_pdf.setChecked(False)
    dialog.riso_plates.setChecked(False)
    dialog.riso_preview.setChecked(False)
    with pytest.raises(ExportError):
        dialog.export_now()
    assert render_calls == 0
    dialog.deleteLater()


def test_export_dialog_riso_zero_plates_report(qapp, settings, tmp_path: Path) -> None:
    """When no ink plates and no preview are written, the dialog reports it cleanly."""
    white = np.full((12, 12, 3), 255, dtype=np.uint8)
    source = white.astype(np.float32) / 255.0
    dialog = ExportDialog(source, PipelineSpec(), render_full=lambda _spec: white)
    dialog.format_box.setCurrentIndex(ed.FORMATS.index("riso"))
    dialog.riso_preview.setChecked(False)
    dialog.path_edit.setText(str(tmp_path / "blank.pdf"))
    written = dialog.export_now()
    assert written == []
    assert "paper" in dialog.report.text().lower()
    dialog.deleteLater()


def test_cli_export_riso_normal_json_and_include_paper(tmp_path: Path, capsys) -> None:
    """`lattice dither export-riso` writes plates, lossless PDF, preview and JSON."""
    img_path = tmp_path / "in.png"
    PILImage.fromarray(_four_band_image(height=24, width=40), mode="RGB").save(img_path)

    preset_path = tmp_path / "riso_preset.json"
    preset_path.write_text(
        json.dumps(
            {
                "version": 1,
                "algorithm_id": "floyd_steinberg",
                "algorithm_params": {},
                "palette": {
                    "source": "custom",
                    "colors": ["#FFFFFF", "#FFE800", "#0078BF", "#000000"],
                },
            }
        ),
        encoding="utf-8",
    )

    out_pdf = tmp_path / "poster.pdf"
    code = top_cli_main(
        [
            "dither",
            "export-riso",
            "--preset",
            str(preset_path),
            "--in",
            str(img_path),
            "--out",
            str(out_pdf),
            "--dpi",
            "300",
            "--bleed",
            "2",
            "--crop-marks",
            "--paper",
            "#FFFFFF",
            "--trapping",
            "1",
            "--opacity",
            "0.8",
            "--json",
        ]
    )
    assert code == EXIT_OK
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["errors"] == []
    assert payload["pdf"] == str(out_pdf)
    assert out_pdf.is_file()
    assert b"/DCTDecode" not in out_pdf.read_bytes()
    assert len(payload["inks"]) >= 2
    assert _count_pdf_pages(out_pdf) == len(payload["inks"])
    for ink in payload["inks"]:
        assert {"index", "name", "hex", "rgb", "coverage"}.issubset(ink.keys())
        assert 0.0 < ink["coverage"] <= 1.0
    assert Path(payload["preview"]).is_file()
    assert all(Path(p).is_file() for p in payload["files"])

    # --no-pdf --no-preview + --include-paper keeps white plate as well.
    out_png = tmp_path / "plates_only.png"
    code2 = dither_cli_main(
        [
            "export-riso",
            "--preset",
            str(preset_path),
            "--in",
            str(img_path),
            "--out",
            str(out_png),
            "--paper",
            "#D7BE9A",
            "--include-paper",
            "--no-pdf",
            "--no-preview",
            "--json",
        ]
    )
    assert code2 == EXIT_OK
    payload2 = json.loads(capsys.readouterr().out)
    assert payload2["ok"] is True
    assert payload2["pdf"] is None
    assert payload2["preview"] is None
    assert len(payload2["plates"]) == len(payload2["inks"])
    assert any(ink["hex"] == "#FFFFFF" for ink in payload2["inks"])


def test_cli_export_riso_validates_before_render_and_errors(tmp_path: Path, capsys) -> None:
    """CLI validates options before loading/rendering and maps failures to §17 exit codes."""
    # Invalid --paper fails with EXIT_USAGE even when --in does not exist (validated first!).
    code_bad_paper = dither_cli_main(
        [
            "export-riso",
            "--preset",
            str(tmp_path / "nonexistent.json"),
            "--in",
            str(tmp_path / "nonexistent.png"),
            "--out",
            str(tmp_path / "out.pdf"),
            "--paper",
            "ZZZZZZ",
            "--json",
        ]
    )
    assert code_bad_paper == EXIT_USAGE
    out_bad = capsys.readouterr()
    assert "Traceback" not in out_bad.err
    assert json.loads(out_bad.out)["ok"] is False

    # All outputs disabled fails with EXIT_USAGE before loading/rendering.
    code_none = dither_cli_main(
        [
            "export-riso",
            "--preset",
            str(tmp_path / "nonexistent.json"),
            "--in",
            str(tmp_path / "nonexistent.png"),
            "--out",
            str(tmp_path / "out.pdf"),
            "--no-pdf",
            "--no-plates",
            "--no-preview",
        ]
    )
    assert code_none == EXIT_USAGE
    capsys.readouterr()

    # Missing input with valid options -> EXIT_INPUT (2).
    code_missing = dither_cli_main(
        [
            "export-riso",
            "--preset",
            str(PRESET_BW),
            "--in",
            str(tmp_path / "missing.png"),
            "--out",
            str(tmp_path / "out.pdf"),
            "--json",
        ]
    )
    assert code_missing == EXIT_INPUT
    out_missing = capsys.readouterr()
    assert "Traceback" not in out_missing.err
    assert json.loads(out_missing.out)["ok"] is False


def test_riso_engine_and_cli_import_without_qt() -> None:
    """Subprocess check proving lattice.riso and dither CLI never import PySide6/Qt."""
    snippet = (
        f"import sys; sys.path.insert(0, {str(ROOT)!r}); "
        "import lattice.riso, lattice.modes.dither.cli; "
        "assert 'PySide6' not in sys.modules, 'PySide6 was imported'; "
        "assert 'PyQt6' not in sys.modules, 'PyQt6 was imported'"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", snippet],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
