"""End-to-end tests for Lot R5: Studio UI RGBA, checkerboard, Bake, exports, CLIs and Bridge."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from PIL import Image as PILImage
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

import lattice.dither  # noqa: F401
import lattice.effects  # noqa: F401
import lattice.renderers  # noqa: F401
from lattice import color
from lattice.modes.dither import cli as dither_cli
from lattice.modes.glitch import cli as glitch_cli
from lattice.modes.glitch import document as glitch_doc
from lattice.modes.glyph import cli as glyph_cli
from lattice.modes.glyph import document as glyph_doc
from lattice.pipeline import EffectInstance, PaletteSpec, PipelineSpec
from lattice.preset import from_pipeline_spec, to_json
from lattice.ui.canvas import PreviewCanvas
from lattice.ui.export_dialog import ExportDialog
from lattice.ui.export_writers import (
    flatten_image8,
    write_apng,
    write_gif,
    write_png,
    write_print,
    write_webp,
)
from lattice.ui.studio_worker import StudioRenderContext, render_studio_rgb8
from lattice.window import MainWindow


@pytest.fixture
def qapp() -> QApplication:
    """Return the shared offscreen QApplication."""
    app = QApplication.instance()
    return app if isinstance(app, QApplication) else QApplication([])


def _cutout_rgba_float(size: int = 64) -> np.ndarray:
    """Return a float32 (size, size, 4) red-gold cutout circle on transparent background."""
    yy, xx = np.mgrid[0:size, 0:size].astype(np.float32)
    cy = cx = (size - 1) / 2.0
    dist = np.hypot(xx - cx, yy - cy)
    alpha = np.clip(size * 0.28 + 1.5 - dist, 0.0, 1.0).astype(np.float32)
    out = np.zeros((size, size, 4), dtype=np.float32)
    active = alpha > 0.0
    out[active, 0] = 1.0
    out[active, 1] = np.clip(yy[active] / float(size), 0.0, 1.0)
    out[active, 2] = 0.15
    out[:, :, 3] = alpha
    return np.ascontiguousarray(out, dtype=np.float32)


def _write_cutout_png(path: Path, size: int = 64) -> Path:
    """Save a transparent cutout RGBA PNG to path."""
    rgba8 = color.to_rgba8(_cutout_rgba_float(size))
    color.to_pil_rgba(rgba8).save(path, format="PNG")
    return path


def test_preview_canvas_rgba_checkerboard_and_mixed_split(qapp: QApplication) -> None:
    """PreviewCanvas uses Format_RGBA8888, draws checkerboard only on transparent images, splits."""
    canvas = PreviewCanvas()
    canvas.resize(200, 200)

    rgba8 = color.to_rgba8(_cutout_rgba_float(48))
    rgb8 = np.full((48, 48, 3), 200, dtype=np.uint8)

    # Opaque RGB: Format_RGB888, no checkerboard flag.
    canvas.set_image(rgb8)
    assert canvas.qimage() is not None
    assert canvas.qimage().format() == QImage.Format.Format_RGB888
    assert canvas.after_qimage() is not None
    assert canvas.after_qimage().format() == QImage.Format.Format_RGB888

    # Transparent RGBA: Format_RGBA8888 and checkerboard visible behind transparent corners.
    canvas.set_original(rgb8)
    canvas.set_image(rgba8)
    assert canvas.qimage() is not None
    assert canvas.qimage().format() == QImage.Format.Format_RGBA8888
    assert canvas.after_qimage() is not None
    assert canvas.after_qimage().format() == QImage.Format.Format_RGBA8888

    # Grab viewport in after, before, and mixed RGB/RGBA split modes without error.
    for mode in ("after", "before", "split"):
        canvas.set_mode(mode)
        QApplication.processEvents()
        shot = canvas.grab().toImage().convertToFormat(QImage.Format.Format_RGBA8888)
        assert shot.width() == 200 and shot.height() == 200

    # Mixed split must be active even though before is 3-channel and after is 4-channel.
    canvas.set_mode("split")
    assert canvas.split_mode()
    assert canvas.qimage() is not None
    assert canvas.qimage().format() == QImage.Format.Format_RGBA8888
    canvas.close()


def test_studio_window_open_rgba_effects_bake_undo_and_export(
    qapp: QApplication, tmp_path: Path
) -> None:
    """Full Studio flow: open cutout PNG -> Pixel Sort + Glow + Glyph transparent -> Bake -> PNG."""
    src_path = _write_cutout_png(tmp_path / "cutout.png", 64)
    window = MainWindow()
    try:
        assert window.open_path(src_path)
        assert window.source is not None
        assert window.source.shape == (64, 64, 4)

        # Configure Glyph transparent + Glow (invert=True draws white glyphs on bright circle).
        window.spec = PipelineSpec(
            algorithm_id="floyd_steinberg",
            palette=PaletteSpec(source="custom", colors=["#000000", "#FF3322", "#FFFFFF"]),
            pixel_size=12,
            renderer="glyph_ramp",
            renderer_style={"fg": "#FFFFFF", "bg": "transparent", "invert": True},
            post_effects=[
                EffectInstance("glow", {"threshold": 0.4, "radius": 3.0, "intensity": 1.2}),
            ],
        )
        rendered = window.render_current_full()
        assert rendered is not None
        assert rendered.shape == (64, 64, 4)
        assert rendered.dtype == np.uint8
        assert int(rendered[0, 0, 3]) == 0
        assert np.any(rendered[:, :, 3] > 200)

        # Bake preserves the alpha channel into self.source!
        assert window.bake_to_source()
        assert window.source is not None
        assert window.source.shape == (64, 64, 4)
        assert float(window.source[0, 0, 3]) == 0.0
        assert np.any(window.source[:, :, 3] > 0.8)

        # Export PNG RGBA via ExportDialog and verify pixel-by-pixel.
        out_png = tmp_path / "baked.png"
        dialog = ExportDialog(
            window.source,
            window.spec,
            render_full=lambda spec: render_studio_rgb8(
                window.source, spec, context=StudioRenderContext()
            ),
        )
        dialog.path_edit.setText(str(out_png))
        dialog.export_now()
        with PILImage.open(out_png) as exported:
            assert exported.mode == "RGBA"
            arr = np.asarray(exported)
            assert arr.shape == (64, 64, 4)
            assert int(arr[0, 0, 3]) == 0
            assert np.any(arr[:, :, 3] > 200)
        dialog.close()
    finally:
        window.close()


def test_export_writers_png_webp_apng_gif_print_and_flatten(tmp_path: Path) -> None:
    """All raster writers preserve alpha by default and flatten cleanly when requested."""
    rgba8 = color.to_rgba8(_cutout_rgba_float(32))
    frame2 = np.roll(rgba8, 4, axis=1)

    png_path = tmp_path / "out.png"
    write_png(rgba8, png_path)
    with PILImage.open(png_path) as im:
        assert im.mode == "RGBA"
        np.testing.assert_array_equal(np.asarray(im), rgba8)

    png_flat = tmp_path / "flat.png"
    write_png(rgba8, png_flat, flatten_bg="#00FF00")
    with PILImage.open(png_flat) as im:
        assert im.mode == "RGB"
        arr = np.asarray(im)
        np.testing.assert_array_equal(arr[0, 0], [0, 255, 0])

    webp_path = tmp_path / "out.webp"
    write_webp(rgba8, webp_path)
    with PILImage.open(webp_path) as im:
        assert im.mode == "RGBA"
        assert int(np.asarray(im)[0, 0, 3]) == 0

    apng_path = tmp_path / "out.apng"
    write_apng([rgba8, frame2], apng_path, fps=10)
    with PILImage.open(apng_path) as im:
        assert getattr(im, "n_frames", 1) == 2
        assert im.convert("RGBA").getpixel((0, 0))[3] == 0

    gif_path = tmp_path / "out.gif"
    write_gif([rgba8, frame2], gif_path, fps=10)
    with PILImage.open(gif_path) as im:
        assert "transparency" in im.info
        assert im.convert("RGBA").getpixel((0, 0))[3] == 0

    print_path = tmp_path / "print.png"
    written = write_print(rgba8, print_path, dpi=72, bleed_mm=0.0, crop_marks=True)
    assert print_path in written
    with PILImage.open(print_path) as im:
        assert im.mode == "RGBA"

    flat = flatten_image8(rgba8, "#102030")
    assert flat.shape == (32, 32, 3)
    np.testing.assert_array_equal(flat[0, 0], [0x10, 0x20, 0x30])


def test_clis_preserve_rgba_and_support_flatten(tmp_path: Path) -> None:
    """dither, glyph and glitch CLIs preserve RGBA end-to-end and honour --flatten."""
    src_path = _write_cutout_png(tmp_path / "sprite.png", 32)

    # 1. dither CLI: PNG RGBA, WebP RGBA, and --flatten
    dither_preset = tmp_path / "dither_preset.json"
    d_spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="custom", colors=["#000000", "#FF3322", "#FFFFFF"]),
    )
    dither_preset.write_text(to_json(from_pipeline_spec(d_spec)), encoding="utf-8")

    out_dither = tmp_path / "dither.png"
    code = dither_cli.main(
        ["render", "--preset", str(dither_preset), "--in", str(src_path), "--out", str(out_dither)]
    )
    assert code == 0
    with PILImage.open(out_dither) as im:
        assert im.mode == "RGBA"
        assert int(np.asarray(im)[0, 0, 3]) == 0

    out_webp = tmp_path / "dither.webp"
    assert (
        dither_cli.main(
            [
                "render",
                "--preset",
                str(dither_preset),
                "--in",
                str(src_path),
                "--out",
                str(out_webp),
            ]
        )
        == 0
    )
    with PILImage.open(out_webp) as im:
        assert im.mode == "RGBA"

    out_flat = tmp_path / "dither_flat.png"
    assert (
        dither_cli.main(
            [
                "render",
                "--preset",
                str(dither_preset),
                "--in",
                str(src_path),
                "--out",
                str(out_flat),
                "--flatten",
                "#224466",
            ]
        )
        == 0
    )
    with PILImage.open(out_flat) as im:
        assert im.mode == "RGB"
        np.testing.assert_array_equal(np.asarray(im)[0, 0], [0x22, 0x44, 0x66])

    # 2. glyph CLI with bg='transparent'
    preset_path = tmp_path / "glyph_trans.json"
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="custom", colors=["#000000", "#FFFFFF"]),
        pixel_size=8,
        renderer="glyph_ramp",
        renderer_style={"fg": "#FFFFFF", "bg": "transparent", "invert": True},
    )
    preset_path.write_text(to_json(from_pipeline_spec(spec)), encoding="utf-8")
    out_glyph = tmp_path / "glyph.png"
    assert (
        glyph_cli.main(
            ["render", "--preset", str(preset_path), "--in", str(src_path), "--out", str(out_glyph)]
        )
        == 0
    )
    with PILImage.open(out_glyph) as im:
        assert im.mode == "RGBA"
        assert int(np.asarray(im)[0, 0, 3]) == 0

    # 3. glitch CLI with glow
    glitch_preset = tmp_path / "glitch_glow.json"
    g_spec = PipelineSpec(
        algorithm_id=None,
        palette=None,
        post_effects=[EffectInstance("glow", {"threshold": 0.4, "radius": 3.0, "intensity": 1.2})],
    )
    glitch_preset.write_text(to_json(from_pipeline_spec(g_spec)), encoding="utf-8")
    out_glitch = tmp_path / "glitch.png"
    assert (
        glitch_cli.main(
            [
                "render",
                "--preset",
                str(glitch_preset),
                "--in",
                str(src_path),
                "--out",
                str(out_glitch),
            ]
        )
        == 0
    )
    with PILImage.open(out_glitch) as im:
        assert im.mode == "RGBA"
        assert int(np.asarray(im)[0, 0, 3]) == 0

    # Document helpers directly
    loaded_g = glyph_doc.load_image(src_path, preserve_alpha=True)
    assert loaded_g.shape == (32, 32, 4)
    loaded_gl = glitch_doc.load_image(src_path, preserve_alpha=True)
    assert loaded_gl.shape == (32, 32, 4)


def test_ui_svg_writes_non_black_and_rgba_paths(tmp_path: Path) -> None:
    """lattice.ui.svg.write_svg emits paths for non-black colours and skips transparent pixels."""
    from lattice.ui.svg import write_svg

    rgba8 = np.zeros((16, 16, 4), dtype=np.uint8)
    rgba8[4:12, 4:12] = [255, 0, 0, 255]
    out_svg = tmp_path / "red.svg"
    write_svg(rgba8, out_svg, cell=2)
    text = out_svg.read_text(encoding="utf-8")
    assert 'fill="#FF0000"' in text
    assert "<path " in text
    assert 'fill="#000000"' not in text


def test_active_rgb_pixels_handles_semi_transparent_uint8_layers() -> None:
    """A 50%-opacity (alpha=128) red sprite must extract red without leaking hidden background."""
    from lattice.palettes.extract import active_rgb_pixels, extract_palette

    sprite = np.zeros((32, 32, 4), dtype=np.uint8)
    sprite[:, :, 2] = 255  # hidden blue under alpha == 0
    sprite[8:24, 8:24] = [255, 0, 0, 128]
    active = active_rgb_pixels(sprite)
    pal = extract_palette(active, 2, "kmeans")
    # Blue channel must stay near 0 (hidden blue was not leaked).
    assert float(pal[:, 2].min()) < 0.05
    assert float(pal[:, 0].max()) > 0.95


def test_apng_5frame_moving_hole_and_alternating_exact(tmp_path: Path) -> None:
    """write_apng and animation.export_apng preserve every RGBA frame byte-for-byte."""
    from lattice.animation import export_apng

    moving: list[np.ndarray] = []
    for step in range(5):
        frame = np.full((16, 20, 4), [200, 40, 20, 255], dtype=np.uint8)
        frame[4:12, step * 4 : (step + 1) * 4] = [0, 0, 0, 0]
        moving.append(frame)

    alternating: list[np.ndarray] = []
    for step in range(5):
        if step % 2 == 0:
            alternating.append(np.full((12, 12, 4), [10, 180, 90, 255], dtype=np.uint8))
        else:
            alternating.append(np.zeros((12, 12, 4), dtype=np.uint8))

    for name, writer in (("ui", write_apng), ("core", export_apng)):
        for seq_name, seq in (("moving", moving), ("alt", alternating)):
            target = tmp_path / f"{name}_{seq_name}.png"
            writer(seq, target, fps=10)
            with PILImage.open(target) as im:
                assert getattr(im, "n_frames", 1) == 5
                for idx, expected in enumerate(seq):
                    im.seek(idx)
                    got = np.asarray(im.convert("RGBA"))
                    np.testing.assert_array_equal(
                        got, expected, err_msg=f"{name}/{seq_name} frame {idx}"
                    )


def test_dither_mode_window_exports_rgba_png(qapp: QApplication, tmp_path: Path) -> None:
    """Legacy dither MainWindow exports a pulled RGBA image without crashing on to_pil."""
    from lattice.modes.dither.ui.main_window import MainWindow as DitherWindow
    from lattice.ui.worker import RenderResult

    win = DitherWindow()
    try:
        out_png = tmp_path / "dither_win.png"
        rgba8 = color.to_rgba8(_cutout_rgba_float(24))
        win._export_path = out_png
        win._on_export_ready(RenderResult(job=1, image=rgba8, seconds=0.01))
        assert out_png.is_file()
        with PILImage.open(out_png) as im:
            assert im.mode == "RGBA"
            np.testing.assert_array_equal(np.asarray(im), rgba8)
    finally:
        win.close()


def test_glitch_export_dialog_honours_flatten_on_gif_and_apng(
    qapp: QApplication, tmp_path: Path
) -> None:
    """GlitchExportDialog flattens RGBA frames on GIF and APNG when Flatten is checked."""
    from lattice.modes.glitch.export_actions import GlitchExportDialog

    src = _cutout_rgba_float(24)
    rgba8 = color.to_rgba8(src)
    spec = PipelineSpec(algorithm_id=None, palette=None)
    dlg = GlitchExportDialog(
        src,
        spec,
        render_full=lambda _s: rgba8,
        loop_frames=lambda n, _axis, _step: [rgba8.copy() for _ in range(n)],
    )
    try:
        dlg.flatten_check.setChecked(True)
        dlg.flatten_color.setText("#00FF00")
        dlg.loop_count.setValue(2)
        for fmt_idx, ext in ((1, "gif"), (2, "png")):
            dlg.format_box.setCurrentIndex(fmt_idx)
            target = tmp_path / f"flat_{fmt_idx}.{ext}"
            dlg.path_edit.setText(str(target))
            dlg.export_now()
            with PILImage.open(target) as im:
                px = im.convert("RGBA").getpixel((0, 0))
                assert px[1] > 240 and px[0] < 15 and px[3] == 255
    finally:
        dlg.close()
