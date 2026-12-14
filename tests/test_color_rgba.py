"""Tests for Lot R1: RGBA premultiplied helpers, cache alpha keys and document I/O."""

from __future__ import annotations

import io
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np  # noqa: E402
import pytest  # noqa: E402
from PIL import Image as PILImage  # noqa: E402

from lattice import color  # noqa: E402
from lattice.cache import PipelineCache, prepare_key, quantise_key  # noqa: E402
from lattice.modes.glitch import document as glitch_document  # noqa: E402
from lattice.modes.glyph import document as glyph_document  # noqa: E402
from lattice.pipeline import PipelineSpec  # noqa: E402

DOCUMENTS = [glyph_document, glitch_document]


def _circle_rgba(size: int = 64, bg: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0),
                 ) -> np.ndarray:
    """Return a float32 (size, size, 4) pure red disc on a uniform RGBA background."""
    yy, xx = np.mgrid[0:size, 0:size].astype(np.float32)
    center = (size - 1) / 2.0
    radius = size / 4.0
    inside = (yy - center) ** 2 + (xx - center) ** 2 <= radius**2
    img = np.empty((size, size, 4), dtype=np.float32)
    img[:] = bg
    img[inside] = (1.0, 0.0, 0.0, 1.0)
    return np.ascontiguousarray(img)


def _border_pixels(rgba: np.ndarray) -> np.ndarray:
    """Return the (N, 4) rows of rgba whose alpha is strictly between 0.05 and 0.95."""
    alpha = rgba[:, :, 3]
    mask = (alpha > 0.05) & (alpha < 0.95)
    return rgba[mask]


# ---------------------------------------------------------------- helpers


def test_is_rgba() -> None:
    assert color.is_rgba(np.zeros((4, 4, 4), dtype=np.float32))
    assert not color.is_rgba(np.zeros((4, 4, 3), dtype=np.float32))
    assert not color.is_rgba(np.zeros((4, 4), dtype=np.float32))
    assert not color.is_rgba(np.zeros((4, 4, 4, 1), dtype=np.float32))


def test_has_transparency_pil_modes() -> None:
    assert not color.has_transparency(PILImage.new("RGB", (4, 4), (255, 0, 0)))
    assert not color.has_transparency(PILImage.new("L", (4, 4), 128))
    assert not color.has_transparency(PILImage.new("1", (4, 4), 1))
    assert not color.has_transparency(PILImage.new("CMYK", (4, 4), (0, 0, 0, 0)))

    opaque = PILImage.new("RGBA", (4, 4), (10, 20, 30, 255))
    assert not color.has_transparency(opaque)

    transparent = PILImage.new("RGBA", (4, 4), (10, 20, 30, 255))
    transparent.putpixel((1, 2), (10, 20, 30, 0))
    assert color.has_transparency(transparent)

    semi = PILImage.new("RGBA", (4, 4), (10, 20, 30, 254))
    assert color.has_transparency(semi)

    assert not color.has_transparency(PILImage.new("LA", (4, 4), (128, 255)))
    assert color.has_transparency(PILImage.new("LA", (4, 4), (128, 0)))

    plain_p = PILImage.new("P", (4, 4), 3)
    assert not color.has_transparency(plain_p)

    p_with = PILImage.new("P", (4, 4), 1)
    p_with.putpixel((0, 0), 0)
    p_with.info["transparency"] = 0
    assert "transparency" in p_with.info
    assert color.has_transparency(p_with)

    # A palette image carrying a transparency key that no pixel uses stays opaque.
    p_unused = PILImage.new("P", (4, 4), 1)
    p_unused.info["transparency"] = 0
    assert not color.has_transparency(p_unused)


def test_has_transparency_ndarray() -> None:
    rgb = np.zeros((4, 4, 3), dtype=np.float32)
    assert not color.has_transparency(rgb)
    assert not color.has_transparency(np.zeros((4, 4), dtype=np.float32))

    rgba_float_opaque = np.ones((4, 4, 4), dtype=np.float32)
    assert not color.has_transparency(rgba_float_opaque)
    rgba_float_semi = rgba_float_opaque.copy()
    rgba_float_semi[2, 2, 3] = 0.5
    assert color.has_transparency(rgba_float_semi)
    rgba_float_near_one = rgba_float_opaque.copy()
    rgba_float_near_one[0, 0, 3] = 1.0 - 1e-9
    assert not color.has_transparency(rgba_float_near_one)

    rgba8_opaque = np.full((4, 4, 4), 255, dtype=np.uint8)
    assert not color.has_transparency(rgba8_opaque)
    rgba8_semi = rgba8_opaque.copy()
    rgba8_semi[1, 1, 3] = 254
    assert color.has_transparency(rgba8_semi)

    rgba16_opaque = np.full((4, 4, 4), 65535, dtype=np.uint16)
    assert not color.has_transparency(rgba16_opaque)
    rgba16_semi = rgba16_opaque.copy()
    rgba16_semi[2, 2, 3] = 65534
    assert color.has_transparency(rgba16_semi)

    # NaN alpha is transparent, never opaque.
    rgba_nan = np.ones((4, 4, 4), dtype=np.float32)
    rgba_nan[3, 1, 3] = np.nan
    assert color.has_transparency(rgba_nan)

    rgba_inf = np.ones((4, 4, 4), dtype=np.float32)
    rgba_inf[0, 0, 3] = np.inf
    assert not color.has_transparency(rgba_inf)


def _png_with_transparency(tmp_path, img: PILImage.Image, transparency) -> PILImage.Image:
    """Save img as PNG with a tRNS chunk and return the reloaded Pillow image."""
    path = tmp_path / f"trns_{img.mode.replace(';', '_')}.png"
    img.save(path, format="PNG", transparency=transparency)
    with PILImage.open(path) as handle:
        assert "transparency" in handle.info
        return handle.copy()


@pytest.mark.parametrize("mode", ["RGB", "L", "1"])
def test_has_transparency_png_trns_chunk(mode, tmp_path) -> None:
    """tRNS keys on non-alpha PNG modes must be detected and honoured by to_float_auto."""
    if mode == "RGB":
        img = PILImage.new("RGB", (4, 4), (200, 100, 50))
        img.putpixel((0, 0), (10, 20, 30))
        key: object = (10, 20, 30)
    elif mode == "L":
        img = PILImage.new("L", (4, 4), 128)
        img.putpixel((0, 0), 5)
        key = 5
    else:
        img = PILImage.new("1", (4, 4), 1)
        img.putpixel((0, 0), 0)
        key = 0

    reloaded = _png_with_transparency(tmp_path, img, key)
    assert reloaded.mode == mode
    assert color.has_transparency(reloaded)

    auto = color.to_float_auto(reloaded)
    assert auto.shape == (4, 4, 4) and auto.dtype == np.float32
    assert auto[0, 0, 3] == 0.0
    assert np.all(auto[1, 1, 3] == 1.0)


def test_has_transparency_png_trns_unused_key(tmp_path) -> None:
    """A tRNS key that no pixel uses leaves the image fully opaque."""
    img = PILImage.new("RGB", (4, 4), (200, 100, 50))
    reloaded = _png_with_transparency(tmp_path, img, (1, 2, 3))
    assert "transparency" in reloaded.info
    assert not color.has_transparency(reloaded)
    assert color.to_float_auto(reloaded).shape == (4, 4, 3)


def test_split_and_merge_alpha() -> None:
    rgb = np.random.default_rng(0).random((6, 5, 3), dtype=np.float32)
    out_rgb, out_alpha = color.split_alpha(rgb)
    assert out_alpha is None
    assert out_rgb is rgb

    rgba = np.random.default_rng(1).random((6, 5, 4), dtype=np.float32)
    out_rgb, out_alpha = color.split_alpha(rgba)
    assert out_rgb.shape == (6, 5, 3) and out_rgb.dtype == np.float32
    assert out_alpha.shape == (6, 5) and out_alpha.dtype == np.float32
    assert np.array_equal(out_rgb, rgba[:, :, :3])
    assert np.array_equal(out_alpha, rgba[:, :, 3])
    assert out_rgb.flags["C_CONTIGUOUS"] and out_alpha.flags["C_CONTIGUOUS"]

    merged = color.merge_alpha(out_rgb, out_alpha)
    assert merged.shape == (6, 5, 4) and merged.dtype == np.float32
    assert np.allclose(merged, rgba, atol=1e-7)

    merged_3d = color.merge_alpha(out_rgb, rgba[:, :, 3:4])
    assert np.allclose(merged_3d, rgba, atol=1e-7)

    assert color.merge_alpha(rgb, None) is rgb

    clipped = color.merge_alpha(np.full((2, 2, 3), 2.0, dtype=np.float32),
                                np.full((2, 2), -1.0, dtype=np.float32))
    assert np.all(clipped == np.array([1.0, 1.0, 1.0, 0.0], dtype=np.float32))


def test_merge_alpha_rejects_bad_shapes() -> None:
    rgb = np.zeros((4, 4, 3), dtype=np.float32)
    with pytest.raises(ValueError, match=r"\(H, W, 3\)"):
        color.merge_alpha(np.zeros((4, 4, 4), dtype=np.float32), np.zeros((4, 4), np.float32))
    with pytest.raises(ValueError, match="alpha array"):
        color.merge_alpha(rgb, np.zeros((4, 4, 3), dtype=np.float32))
    with pytest.raises(ValueError, match="alpha shape"):
        color.merge_alpha(rgb, np.zeros((3, 4), dtype=np.float32))
    with pytest.raises(ValueError, match="alpha array"):
        color.merge_alpha(rgb, np.zeros((4, 4, 2), dtype=np.float32))


def test_to_float_rgba_and_auto() -> None:
    pil_rgba = PILImage.new("RGBA", (3, 2), (255, 0, 0, 128))
    out = color.to_float_rgba(pil_rgba)
    assert out.shape == (2, 3, 4) and out.dtype == np.float32
    assert out.flags["C_CONTIGUOUS"]
    assert np.allclose(out[0, 0], [1.0, 0.0, 0.0, 128 / 255.0], atol=1e-6)

    pil_rgb = PILImage.new("RGB", (3, 2), (10, 20, 30))
    out_rgb = color.to_float_rgba(pil_rgb)
    assert out_rgb.shape == (2, 3, 4)
    assert np.all(out_rgb[:, :, 3] == 1.0)

    assert color.to_float_auto(pil_rgb).shape == (2, 3, 3)
    assert color.to_float_auto(pil_rgba).shape == (2, 3, 4)
    opaque = PILImage.new("RGBA", (3, 2), (255, 0, 0, 255))
    assert color.to_float_auto(opaque).shape == (2, 3, 3)


def test_to_rgba8_rounding_matches_to_rgb8() -> None:
    rng = np.random.default_rng(2)
    rgba = rng.random((9, 7, 4), dtype=np.float32)
    rgba8 = color.to_rgba8(rgba)
    assert rgba8.dtype == np.uint8 and rgba8.shape == (9, 7, 4)
    assert np.array_equal(rgba8[:, :, :3], color.to_rgb8(rgba[:, :, :3]))
    assert np.array_equal(
        rgba8[:, :, 3],
        np.floor(np.clip(rgba[:, :, 3], 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8),
    )

    rgb = rng.random((9, 7, 3), dtype=np.float32)
    rgba8_from_rgb = color.to_rgba8(rgb)
    assert rgba8_from_rgb.shape == (9, 7, 4)
    assert np.all(rgba8_from_rgb[:, :, 3] == 255)
    assert np.array_equal(rgba8_from_rgb[:, :, :3], color.to_rgb8(rgb))


@pytest.mark.parametrize("shape", [(9, 7), (9, 7, 2), (9, 7, 5), (9, 7, 4, 1)])
def test_to_rgba8_rejects_bad_shapes(shape) -> None:
    with pytest.raises(ValueError, match=r"\(H, W, 3\) or \(H, W, 4\)"):
        color.to_rgba8(np.zeros(shape, dtype=np.float32))


def test_to_pil_rgba_and_auto() -> None:
    rgba8 = np.zeros((5, 4, 4), dtype=np.uint8)
    rgba8[:, :, 3] = 255
    pil = color.to_pil_rgba(rgba8)
    assert pil.mode == "RGBA" and pil.size == (4, 5)

    with pytest.raises(ValueError, match="H, W, 4"):
        color.to_pil_rgba(np.zeros((5, 4, 3), dtype=np.uint8))

    assert color.to_pil_auto(np.zeros((5, 4, 3), dtype=np.uint8)).mode == "RGB"
    assert color.to_pil_auto(rgba8).mode == "RGBA"


# ------------------------------------------------------- premultiply cycle


def test_premultiply_and_unpremultiply_basics() -> None:
    rgba = np.array([[[0.8, 0.4, 0.2, 0.5], [1.0, 1.0, 1.0, 1.0], [0.3, 0.6, 0.9, 0.0]]],
                     dtype=np.float32)
    pre = color.premultiply(rgba)
    assert pre.shape == rgba.shape and pre.dtype == np.float32
    assert np.allclose(pre[0, 0], [0.4, 0.2, 0.1, 0.5], atol=1e-7)
    assert np.array_equal(pre[0, 1], rgba[0, 1])
    assert np.allclose(pre[0, 2], [0.0, 0.0, 0.0, 0.0], atol=1e-7)
    # Input is not mutated and out-of-range values are clipped first.
    assert rgba[0, 0, 0] == 0.8
    out_of_range = np.array([[[2.0, -1.0, 0.5, 2.0]]], dtype=np.float32)
    pre_clipped = color.premultiply(out_of_range)
    assert np.allclose(pre_clipped[0, 0], [1.0, 0.0, 0.5, 1.0], atol=1e-7)

    back = color.unpremultiply(pre)
    assert np.all(np.isfinite(back))
    assert np.allclose(back[0, 0], rgba[0, 0], atol=1e-6)
    assert np.allclose(back[0, 1], rgba[0, 1], atol=1e-6)
    assert np.allclose(back[0, 2], [0.0, 0.0, 0.0, 0.0], atol=1e-7)


def test_unpremultiply_edge_alphas_and_no_nan() -> None:
    rgba = np.array([[
        [1.0, 0.0, 0.0, 0.0],
        [1.0, 0.0, 0.0, 1e-9],
        [0.5, 0.5, 0.5, 1e-6],
        [2.0, 3.0, 4.0, 0.5],
        [0.2, 0.4, 0.6, 1.0],
    ]], dtype=np.float32)
    out = color.unpremultiply(rgba)
    assert np.all(np.isfinite(out))
    assert np.all(out[0, 0] == 0.0)  # alpha == 0 -> rgb 0, alpha 0
    assert np.all(out[0, 1] == 0.0)  # alpha <= eps -> rgb 0, alpha 0
    assert out[0, 2, 3] == 0.0 and np.all(out[0, 2, :3] == 0.0)
    # rgb_pre larger than alpha clips to 1 instead of exploding.
    assert np.allclose(out[0, 3], [1.0, 1.0, 1.0, 0.5], atol=1e-6)
    # alpha == 1 is the identity.
    assert np.allclose(out[0, 4], rgba[0, 4], atol=1e-7)


def test_premultiply_unpremultiply_roundtrip() -> None:
    rng = np.random.default_rng(3)
    rgba = rng.random((16, 16, 4), dtype=np.float32)
    rgba[:, :, 3] = np.clip(rgba[:, :, 3], 0.01, 1.0)  # keep alpha > eps
    roundtrip = color.unpremultiply(color.premultiply(rgba))
    assert np.allclose(roundtrip, rgba, atol=1e-6)
    opaque = np.ones((4, 4, 4), dtype=np.float32)
    opaque[:, :, :3] = rng.random((4, 4, 3), dtype=np.float32)
    exact = color.unpremultiply(color.premultiply(opaque))
    assert np.array_equal(exact, opaque)


_RGBA_OPERATIONS = [
    (color.premultiply, ()),
    (color.unpremultiply, ()),
    (color.flatten_rgba, ()),
    (color.downscale_rgba, (2,)),
    (color.gaussian_blur_rgba, (1.5,)),
]


@pytest.mark.parametrize("operation,args", _RGBA_OPERATIONS)
def test_rgba_operations_reject_integer_dtypes(operation, args) -> None:
    """A 0..255 or 0..65535 buffer must fail loudly, not be read as 0..1."""
    for dtype in (np.uint8, np.uint16, np.int32):
        with pytest.raises(ValueError, match="floating-point"):
            operation(np.zeros((4, 4, 4), dtype=dtype), *args)


@pytest.mark.parametrize("operation,args", _RGBA_OPERATIONS)
def test_rgba_operations_reject_bad_shapes(operation, args) -> None:
    for shape in ((4, 4, 3), (4, 4), (4, 4, 4, 1)):
        with pytest.raises(ValueError, match=r"\(H, W, 4\)"):
            operation(np.zeros(shape, dtype=np.float32), *args)


@pytest.mark.parametrize("eps", [-1e-6, -1.0, float("nan"), float("inf")])
def test_unpremultiply_rejects_bad_eps(eps) -> None:
    with pytest.raises(ValueError, match="eps"):
        color.unpremultiply(np.zeros((2, 2, 4), dtype=np.float32), eps=eps)


def test_unpremultiply_sanitises_nan_inputs() -> None:
    rgba_pre = np.array(
        [[[np.nan, 0.5, np.nan, np.nan], [1.0, 0.0, 0.0, 1.0]]], dtype=np.float32
    )
    out = color.unpremultiply(rgba_pre)
    assert np.all(np.isfinite(out))
    assert np.all(out[0, 0] == 0.0)
    assert np.allclose(out[0, 1], [1.0, 0.0, 0.0, 1.0], atol=1e-7)


def test_nan_under_zero_alpha_does_not_pollute_rgba_helpers() -> None:
    rgba = np.zeros((9, 9, 4), dtype=np.float32)
    rgba[:, :, 3] = 1.0
    rgba[4, 4] = (np.nan, np.nan, np.nan, 0.0)
    before = rgba.copy()

    pre = color.premultiply(rgba)
    assert np.all(np.isfinite(pre))
    assert np.all(pre[4, 4] == 0.0)

    blurred = color.gaussian_blur_rgba(rgba, 1.5)
    assert blurred.shape == rgba.shape
    assert np.all(np.isfinite(blurred))

    assert np.array_equal(rgba, before, equal_nan=True)


def test_rgba_helpers_never_mutate_or_alias_their_input() -> None:
    src = _circle_rgba(16)
    before = src.copy()

    # factor <= 1 and sigma <= 0 return a fresh copy, never the input itself.
    for factor in (1, 0, -3):
        out = color.downscale_rgba(src, factor)
        assert out.shape == src.shape and out.dtype == np.float32
        assert out is not src and out.flags["C_CONTIGUOUS"]
        out[:] = 0.25
        assert np.array_equal(src, before)

    for sigma in (0.0, -1.0):
        out = color.gaussian_blur_rgba(src, sigma)
        assert out.shape == src.shape and out.dtype == np.float32
        assert out is not src and out.flags["C_CONTIGUOUS"]
        out[:] = 0.25
        assert np.array_equal(src, before)

    assert color.downscale_rgba(src, 2).shape == (8, 8, 4)
    assert color.gaussian_blur_rgba(src, 1.0).shape == src.shape
    assert np.array_equal(src, before)


def test_empty_rgba_arrays() -> None:
    empty = np.zeros((0, 0, 4), dtype=np.float32)
    assert color.premultiply(empty).shape == (0, 0, 4)
    assert color.unpremultiply(empty).shape == (0, 0, 4)
    assert color.flatten_rgba(empty).shape == (0, 0, 3)
    assert color.downscale_rgba(empty, 3).shape == (0, 0, 4)


# ------------------------------------------------------------- full cycle


@pytest.mark.parametrize("bg", [(0.0, 0.0, 0.0, 0.0), (1.0, 1.0, 1.0, 0.0)])
def test_downscale_rgba_cycle_keeps_pure_red_edges(bg, tmp_path) -> None:
    """PNG RGBA red disc on transparent -> downscale -> PNG: border pixels stay pure red."""
    src = _circle_rgba(64, bg)
    small = color.downscale_rgba(src, 4)
    assert small.shape == (16, 16, 4) and small.dtype == np.float32

    border = _border_pixels(small)
    assert border.size > 0, "expected semi-transparent border pixels after downscale"
    assert np.all(border[:, 0] > 0.99)
    assert np.all(border[:, 1] < 0.01)
    assert np.all(border[:, 2] < 0.01)

    # Delegation through downscale() gives the same array.
    assert np.array_equal(color.downscale(src, 4), small)
    assert np.array_equal(color.downscale(src, 1), src)
    assert color.downscale(src, 1).flags["C_CONTIGUOUS"]

    rgba8 = color.to_rgba8(small)
    pil = color.to_pil_rgba(rgba8)
    assert pil.mode == "RGBA"

    png_path = tmp_path / "disc.png"
    pil.save(png_path, format="PNG")
    with PILImage.open(png_path) as reloaded:
        assert reloaded.mode == "RGBA"
        back = color.to_float_rgba(reloaded)
    assert back.shape == (16, 16, 4)

    mask8 = (back[:, :, 3] > 0.05) & (back[:, :, 3] < 0.95)
    border8 = back[mask8]
    assert border8.size > 0
    assert np.all(border8[:, 0] > 0.99)
    assert np.all(border8[:, 1] < 0.01)
    assert np.all(border8[:, 2] < 0.01)


@pytest.mark.parametrize("bg", [(0.0, 0.0, 0.0, 0.0), (1.0, 1.0, 1.0, 0.0)])
def test_gaussian_blur_rgba_keeps_pure_red_edges(bg) -> None:
    src = _circle_rgba(64, bg)
    blurred = color.gaussian_blur_rgba(src, 3.0)
    assert blurred.shape == src.shape and blurred.dtype == np.float32
    assert np.all(np.isfinite(blurred))

    border = _border_pixels(blurred)
    assert border.size > 0, "expected semi-transparent border pixels after blur"
    assert np.all(border[:, 0] > 0.99)
    assert np.all(border[:, 1] < 0.01)
    assert np.all(border[:, 2] < 0.01)

    # Delegation through gaussian_blur() and the sigma <= 0 no-op.
    assert np.array_equal(color.gaussian_blur(src, 3.0), blurred)
    assert np.array_equal(color.gaussian_blur(src, 0.0), src)


def test_flatten_rgba() -> None:
    rgba = np.array([[[1.0, 0.0, 0.0, 0.5], [1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 1.0]]],
                     dtype=np.float32)
    flat_white = color.flatten_rgba(rgba)
    assert flat_white.shape == (1, 3, 3) and flat_white.dtype == np.float32
    assert np.allclose(flat_white[0, 0], [1.0, 0.5, 0.5], atol=1e-6)
    assert np.allclose(flat_white[0, 1], [1.0, 1.0, 1.0], atol=1e-6)
    assert np.allclose(flat_white[0, 2], [0.0, 1.0, 0.0], atol=1e-6)

    flat_black = color.flatten_rgba(rgba, bg=(0.0, 0.0, 0.0))
    assert np.allclose(flat_black[0, 0], [0.5, 0.0, 0.0], atol=1e-6)
    assert np.allclose(flat_black[0, 1], [0.0, 0.0, 0.0], atol=1e-6)


def test_upscale_nearest_supports_4_channels() -> None:
    rgba = np.arange(2 * 3 * 4, dtype=np.float32).reshape(2, 3, 4) / 100.0
    up = color.upscale_nearest(rgba, 2, (4, 6))
    assert up.shape == (4, 6, 4) and up.dtype == np.float32
    assert np.array_equal(up[0, 0], rgba[0, 0])
    assert np.array_equal(up[2, 2], rgba[1, 1])
    assert np.array_equal(up[3, 5], rgba[1, 2])
    cropped = color.upscale_nearest(rgba, 2, (3, 5))
    assert cropped.shape == (3, 5, 4)
    assert np.array_equal(color.upscale_nearest(rgba, 1, (2, 3)), rgba)
    assert color.upscale_nearest(rgba, 1, (1, 2)).shape == (1, 2, 4)


# ------------------------------------------------------------------- cache


def _spec() -> PipelineSpec:
    return PipelineSpec(algorithm_id=None, palette=None)


def test_prepare_key_carries_alpha_flag() -> None:
    spec = _spec()
    rgb = np.random.default_rng(0).random((8, 8, 3), dtype=np.float32)
    rgba = np.random.default_rng(0).random((8, 8, 4), dtype=np.float32)

    key_rgb = prepare_key(rgb, spec, None)
    key_rgba = prepare_key(rgba, spec, None)
    assert key_rgb != key_rgba

    # has_alpha=None infers from the array; an explicit flag overrides the inference.
    assert prepare_key(rgb, spec, None, has_alpha=False) == key_rgb
    assert prepare_key(rgba, spec, None, has_alpha=None) == key_rgba
    assert prepare_key(rgb, spec, None, has_alpha=True) != key_rgb
    assert prepare_key(rgba, spec, None, has_alpha=False) != key_rgba

    # px_scale default is unchanged.
    assert prepare_key(rgb, spec, None) == prepare_key(rgb, spec, None, 1.0)


def test_quantise_key_carries_preserve_alpha() -> None:
    spec = _spec()
    src = np.zeros((8, 8, 3), dtype=np.float32)
    prep = prepare_key(src, spec, None)
    key_default = quantise_key(prep, spec)
    assert key_default == quantise_key(prep, spec, preserve_alpha=False)
    assert key_default != quantise_key(prep, spec, preserve_alpha=True)


def test_pipeline_cache_handles_rgba_buffers() -> None:
    spec = _spec()
    rgb = np.random.default_rng(1).random((8, 8, 3), dtype=np.float32)
    rgba = np.random.default_rng(1).random((8, 8, 4), dtype=np.float32)

    cache_rgb = PipelineCache()
    cache_rgba = PipelineCache()
    key_rgb = prepare_key(rgb, spec, None)
    key_rgba = prepare_key(rgba, spec, None)

    cache_rgb.put_prepare(key_rgb, rgb, (8, 8))
    cache_rgba.put_prepare(key_rgba, rgba, (8, 8))

    # float32 (H, W, 4) costs exactly 4/3 of (H, W, 3): +33%.
    assert cache_rgb.bytes_used == 8 * 8 * 3 * 4
    assert cache_rgba.bytes_used == 8 * 8 * 4 * 4
    assert cache_rgba.bytes_used * 3 == cache_rgb.bytes_used * 4

    got_rgb, target_rgb = cache_rgb.get_prepare(key_rgb)
    got_rgba, target_rgba = cache_rgba.get_prepare(key_rgba)
    assert target_rgb == (8, 8) and target_rgba == (8, 8)
    assert got_rgba.shape == (8, 8, 4) and got_rgba.dtype == np.float32
    assert np.array_equal(got_rgb, rgb) and np.array_equal(got_rgba, rgba)

    # Stored buffers are read-only; getters return writeable copies (isolation).
    entry = next(iter(cache_rgba._prepare.values()))
    assert not entry.image.flags.writeable
    assert got_rgba.flags.writeable
    got_rgba[:] = 0.0
    again, _ = cache_rgba.get_prepare(key_rgba)
    assert np.array_equal(again, rgba)

    # Distinct keys: the RGBA key never hits the RGB entry.
    assert cache_rgb.get_prepare(key_rgba) is None

    # Level 2 path with a (H, W, 4) frame.
    qkey = quantise_key(key_rgba, spec, preserve_alpha=True)
    cache_rgba.put_quantise(qkey, rgba, (8, 8))
    frame, _ = cache_rgba.get_quantise(qkey)
    assert frame.shape == (8, 8, 4)
    assert np.array_equal(frame, rgba)
    assert cache_rgba.bytes_used == 2 * 8 * 8 * 4 * 4


# --------------------------------------------------------------- documents


@pytest.fixture(params=DOCUMENTS, ids=["glyph", "glitch"])
def document(request):
    """Both document modules, exercised through the same contract."""
    return request.param


@pytest.fixture
def rgb_png(tmp_path) -> str:
    path = tmp_path / "opaque.png"
    PILImage.new("RGB", (6, 4), (200, 100, 50)).save(path, format="PNG")
    return str(path)


@pytest.fixture
def rgba_png(tmp_path) -> str:
    img = PILImage.new("RGBA", (6, 4), (255, 0, 0, 255))
    img.putpixel((0, 0), (0, 0, 0, 0))
    path = tmp_path / "transparent.png"
    img.save(path, format="PNG")
    return str(path)


def test_document_load_image_modes(document, rgb_png, rgba_png) -> None:
    rgb = document.load_image(rgb_png)
    assert rgb.shape == (4, 6, 3) and rgb.dtype == np.float32

    # Default flattens transparency over white, retrocompatible RGB output.
    flat = document.load_image(rgba_png)
    assert flat.shape == (4, 6, 3)
    assert np.allclose(flat[0, 0], [1.0, 1.0, 1.0], atol=1e-6)

    kept = document.load_image(rgba_png, preserve_alpha=True)
    assert kept.shape == (4, 6, 4) and kept.dtype == np.float32
    assert kept[0, 0, 3] == 0.0
    assert np.allclose(kept[1, 1], [1.0, 0.0, 0.0, 1.0], atol=1e-6)

    # An opaque source stays RGB even with preserve_alpha=True.
    opaque_kept = document.load_image(rgb_png, preserve_alpha=True)
    assert opaque_kept.shape == (4, 6, 3)

    with pytest.raises(document.DocumentError):
        document.load_image(rgb_png + ".missing")


def test_document_load_image_rgba(document, rgb_png, rgba_png) -> None:
    from_rgba = document.load_image_rgba(rgba_png)
    assert from_rgba.shape == (4, 6, 4) and from_rgba.dtype == np.float32
    assert from_rgba[0, 0, 3] == 0.0

    from_rgb = document.load_image_rgba(rgb_png)
    assert from_rgb.shape == (4, 6, 4)
    assert np.all(from_rgb[:, :, 3] == 1.0)
    assert np.allclose(from_rgb[0, 0, :3], [200 / 255.0, 100 / 255.0, 50 / 255.0], atol=1e-6)

    with pytest.raises(document.DocumentError):
        document.load_image_rgba(rgb_png + ".missing")

    assert "load_image_rgba" in document.__all__


def test_document_png_bytes_rgb_and_rgba(document) -> None:
    rgb8 = np.full((5, 7, 3), 128, dtype=np.uint8)
    with PILImage.open(io.BytesIO(document.png_bytes(rgb8))) as img:
        assert img.mode == "RGB"
        assert np.array_equal(np.asarray(img), rgb8)

    rgba8 = np.zeros((5, 7, 4), dtype=np.uint8)
    rgba8[:, :, 0] = 255
    rgba8[:, :, 3] = 200
    rgba8[0, 0, 3] = 0
    with PILImage.open(io.BytesIO(document.png_bytes(rgba8))) as img:
        assert img.mode == "RGBA"
        back = np.asarray(img)
        assert np.array_equal(back, rgba8)
