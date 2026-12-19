"""Tests for Lot R2: RGBA pipeline and alpha-aware dithering kernels."""

from __future__ import annotations

import numpy as np
import pytest

import lattice.dither  # noqa: F401
import lattice.effects  # noqa: F401
import lattice.renderers  # noqa: F401
from lattice import color, presets
from lattice import preset as preset_v3
from lattice.cache import PipelineCache, prepare_key, quantise_key
from lattice.dither.yliluoma import yliluoma2
from lattice.pipeline import (
    EffectInstance,
    PaletteSpec,
    PipelineSpec,
    render,
    render_rgba,
    render_with_palette,
    render_with_palette_rgba,
    resolve_palette,
)
from lattice.registry import list_algorithms

RED_PALETTE = PaletteSpec(source="custom", colors=["#000000", "#FF0000", "#FFFFFF"])
BW_PALETTE = PaletteSpec(source="custom", colors=["#000000", "#FFFFFF"])
GRAY_PALETTE = PaletteSpec(source="custom", colors=["#000000", "#808080", "#FFFFFF"])


def _red_circle_rgba(
    size: int = 48,
    *,
    hidden_rgb: tuple[float, float, float] = (0.0, 0.0, 0.0),
    soft_edge: bool = True,
) -> np.ndarray:
    """Build a float32 (size, size, 4) pure red circle on a transparent background."""
    yy, xx = np.mgrid[0:size, 0:size].astype(np.float32)
    cy = (size - 1) / 2.0
    cx = (size - 1) / 2.0
    radius = size * 0.32
    dist = np.hypot(xx - cx, yy - cy)
    if soft_edge:
        alpha = np.clip(radius + 1.0 - dist, 0.0, 1.0).astype(np.float32)
    else:
        alpha = (dist <= radius).astype(np.float32)
    out = np.empty((size, size, 4), dtype=np.float32)
    opaque = alpha > 0.0
    out[:, :, 0] = np.where(opaque, 1.0, hidden_rgb[0])
    out[:, :, 1] = np.where(opaque, 0.0, hidden_rgb[1])
    out[:, :, 2] = np.where(opaque, 0.0, hidden_rgb[2])
    out[:, :, 3] = alpha
    return np.ascontiguousarray(out, dtype=np.float32)


def _alpha_ramp_rgba(height: int = 32, width: int = 64) -> np.ndarray:
    """Build a solid mid-grey image with a horizontal alpha ramp from 0 to 1."""
    out = np.empty((height, width, 4), dtype=np.float32)
    out[:, :, :3] = 0.65
    out[:, :, 3] = np.linspace(0.0, 1.0, width, dtype=np.float32)[None, :]
    return np.ascontiguousarray(out, dtype=np.float32)


@pytest.mark.parametrize(
    "algo_id",
    [
        "floyd_steinberg",
        "atkinson",
        "bayer_8",
        "ostromoukhov",
        "dot_diffusion",
        "riemersma",
        "direct_binary_search",
        "halftone_dots",
        "yliluoma1",
        "yliluoma2",
        "custom_diffusion",
        "custom_ordered",
        "threshold",
        "random",
    ],
)
def test_red_circle_no_halo_and_hidden_color_invariant(algo_id: str) -> None:
    """A pure red circle on transparent background must have zero halo and ignore hidden RGB."""
    src_black = _red_circle_rgba(40, hidden_rgb=(0.0, 0.0, 0.0), soft_edge=True)
    src_white = _red_circle_rgba(40, hidden_rgb=(1.0, 1.0, 1.0), soft_edge=True)
    spec = PipelineSpec(algorithm_id=algo_id, palette=RED_PALETTE, alpha_mode="preserve")

    out_black = render(src_black, spec)
    out_white = render(src_white, spec)

    assert out_black.shape == (40, 40, 4)
    assert out_black.dtype == np.uint8
    np.testing.assert_array_equal(out_black, out_white)

    transparent = src_black[:, :, 3] <= 1e-4
    assert np.all(out_black[transparent] == 0)

    opaque = src_black[:, :, 3] > 0.99
    if algo_id not in ("halftone_dots", "threshold", "random", "yliluoma1"):
        # Pure red is directly in RED_PALETTE: no dark/white bleed from transparent background.
        assert np.all(out_black[opaque, 0] == 255)
        assert np.all(out_black[opaque, 1] == 0)
        assert np.all(out_black[opaque, 2] == 0)
    assert np.all(out_black[opaque, 3] == 255)


def test_all_registered_algorithms_hidden_color_invariant() -> None:
    """Every registered algorithm ignores the RGB stored underneath alpha == 0."""
    src_a = _red_circle_rgba(24, hidden_rgb=(0.0, 0.0, 0.0), soft_edge=False)
    src_b = _red_circle_rgba(24, hidden_rgb=(0.9, 0.8, 0.7), soft_edge=False)
    for info in list_algorithms():
        spec = PipelineSpec(algorithm_id=info.id, palette=RED_PALETTE)
        out_a = render(src_a, spec)
        out_b = render(src_b, spec)
        assert out_a.shape == (24, 24, 4), info.id
        np.testing.assert_array_equal(out_a, out_b, err_msg=f"algorithm {info.id} leaked alpha=0")
        assert np.all(out_a[src_a[:, :, 3] == 0.0] == 0), info.id


def test_alpha_modes_preserve_threshold_dither() -> None:
    """preserve keeps continuous alpha, threshold binarises at threshold, dither dithers alpha."""
    src = _alpha_ramp_rgba(24, 64)

    out_preserve = render(src, PipelineSpec(algorithm_id="floyd_steinberg", palette=BW_PALETTE))
    expected_alpha = color.to_rgba8(src)[:, :, 3]
    np.testing.assert_array_equal(out_preserve[:, :, 3], expected_alpha)

    out_thresh_low = render(
        src,
        PipelineSpec(
            algorithm_id="floyd_steinberg",
            palette=BW_PALETTE,
            alpha_mode="threshold",
            alpha_threshold=0.25,
        ),
    )
    out_thresh_high = render(
        src,
        PipelineSpec(
            algorithm_id="floyd_steinberg",
            palette=BW_PALETTE,
            alpha_mode="threshold",
            alpha_threshold=0.75,
        ),
    )
    assert set(np.unique(out_thresh_low[:, :, 3])).issubset({0, 255})
    assert set(np.unique(out_thresh_high[:, :, 3])).issubset({0, 255})
    assert int(np.sum(out_thresh_low[:, :, 3] == 255)) > int(
        np.sum(out_thresh_high[:, :, 3] == 255)
    )

    for algo_id in ("floyd_steinberg", "bayer_8"):
        out_dither = render(
            src,
            PipelineSpec(
                algorithm_id=algo_id,
                palette=BW_PALETTE,
                alpha_mode="dither",
            ),
        )
        alpha_u8 = out_dither[:, :, 3]
        assert set(np.unique(alpha_u8)) == {0, 255}
        # On a linear 0..1 ramp, mean alpha should be close to 50%.
        mean_ratio = float(np.mean(alpha_u8 == 255))
        assert 0.42 <= mean_ratio <= 0.58, f"{algo_id} alpha mean={mean_ratio}"


def test_invalid_alpha_mode_raises() -> None:
    """An unknown alpha_mode raises ValueError cleanly."""
    src = _red_circle_rgba(16)
    spec = PipelineSpec(algorithm_id="floyd_steinberg", palette=BW_PALETTE, alpha_mode="invalid")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="alpha_mode"):
        render(src, spec)


def test_rgb_backward_compatibility_and_render_rgba() -> None:
    """3-channel RGB stays 3-channel by default; render_rgba and preserve_alpha return 4."""
    rng = np.random.default_rng(123)
    rgb = np.ascontiguousarray(rng.random((24, 32, 3), dtype=np.float32))
    spec = PipelineSpec(algorithm_id="floyd_steinberg", palette=RED_PALETTE)

    out_rgb = render(rgb, spec)
    out_rgba = render_rgba(rgb, spec)
    out_preserve = render(rgb, spec, preserve_alpha=True)

    assert out_rgb.shape == (24, 32, 3)
    assert out_rgba.shape == (24, 32, 4)
    assert out_preserve.shape == (24, 32, 4)
    np.testing.assert_array_equal(out_rgba[:, :, :3], out_rgb)
    assert np.all(out_rgba[:, :, 3] == 255)
    np.testing.assert_array_equal(out_preserve, out_rgba)

    # Fully opaque RGBA must match RGB on RGB channels for every algorithm family.
    opaque_rgba = np.concatenate([rgb, np.ones((24, 32, 1), dtype=np.float32)], axis=2)
    for algo_id in ("floyd_steinberg", "atkinson", "ostromoukhov", "bayer_8", "dot_diffusion"):
        s = PipelineSpec(algorithm_id=algo_id, palette=RED_PALETTE)
        r3 = render(rgb, s)
        r4 = render(opaque_rgba, s)
        assert r4.shape == (24, 32, 4)
        np.testing.assert_array_equal(r4[:, :, :3], r3, err_msg=algo_id)
        assert np.all(r4[:, :, 3] == 255)


def test_pixel_size_and_subgrid_rgba_no_halo() -> None:
    """Downscaled cells (square and non-square) and subgrid renderers avoid halos."""
    src = _red_circle_rgba(48, hidden_rgb=(0.0, 0.0, 0.0), soft_edge=True)

    spec_px = PipelineSpec(algorithm_id="floyd_steinberg", palette=RED_PALETTE, pixel_size=4)
    out_px = render(src, spec_px)
    assert out_px.shape == (48, 48, 4)
    semi = (out_px[:, :, 3] > 20) & (out_px[:, :, 3] < 240)
    if np.any(semi):
        assert np.all(out_px[semi, 0] == 255)
        assert np.all(out_px[semi, 1] == 0)
        assert np.all(out_px[semi, 2] == 0)

    # Renderer with subgrid (2, 4) and non-square cells (bitmask braille).
    spec_sub = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=RED_PALETTE,
        pixel_size=4,
        renderer="braille",
    )
    out_sub = render(src, spec_sub)
    assert out_sub.shape == (48, 48, 4)
    assert np.any(out_sub[:, :, 3] == 0)
    assert np.any(out_sub[:, :, 3] == 255)


def test_extracted_palette_and_tone_steps_ignore_transparent_pixels() -> None:
    """Extracted palette, auto_levels, fit_palette and pre_blur ignore transparent black."""
    src = _red_circle_rgba(48, hidden_rgb=(0.0, 0.0, 0.0), soft_edge=True)
    # Give the circle two shades of bright red/yellow so extraction has >= 2 colours.
    opaque = src[:, :, 3] > 0.0
    yy, _ = np.mgrid[0:48, 0:48]
    src[:, :, 1] = np.where(opaque & (yy > 24), 0.8, 0.0)

    pal = resolve_palette(PaletteSpec(source="extracted", extract_k=2), src)
    # Neither extracted colour should be transparent background black (0, 0, 0).
    assert np.all(pal[:, 0] > 0.5)

    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="extracted", extract_k=2),
        auto_levels=True,
        fit_palette=True,
        pre_blur=1.0,
        brightness=0.05,
        contrast=0.1,
        saturation=0.1,
    )
    out = render(src, spec)
    assert out.shape == (48, 48, 4)
    assert np.all(out[0, 0] == 0)
    assert np.any(out[:, :, 3] > 0)


def test_pipeline_cache_rgba_parity_and_invalidation() -> None:
    """PipelineCache returns bit-identical RGBA renders and invalidates on alpha_mode changes."""
    src = _alpha_ramp_rgba(24, 32)
    cache = PipelineCache(max_entries=16)
    explicit_pal = np.array([[0.0, 0.0, 0.0], [1.0, 1.0, 1.0]], dtype=np.float32)

    spec_p = PipelineSpec(algorithm_id="floyd_steinberg", palette=BW_PALETTE, alpha_mode="preserve")
    spec_t = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=BW_PALETTE,
        alpha_mode="threshold",
        alpha_threshold=0.5,
    )
    spec_t2 = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=BW_PALETTE,
        alpha_mode="threshold",
        alpha_threshold=0.8,
    )
    spec_d = PipelineSpec(algorithm_id="floyd_steinberg", palette=BW_PALETTE, alpha_mode="dither")

    for spec in (spec_p, spec_t, spec_t2, spec_d):
        expected = render(src, spec)
        first = render(src, spec, cache=cache)
        second = render(src, spec, cache=cache)
        np.testing.assert_array_equal(first, expected)
        np.testing.assert_array_equal(second, expected)

    # Distinct alpha_mode / alpha_threshold must yield distinct outputs (no false cache hit).
    out_t = render_with_palette(src, spec_t, explicit_pal, cache=cache)
    out_t2 = render_with_palette(src, spec_t2, explicit_pal, cache=cache)
    assert not np.array_equal(out_t, out_t2)


def test_continuous_mode_and_effects_on_rgba() -> None:
    """Continuous mode (algorithm=None) and pre/post effects keep alpha intact in Lot R2."""
    src = _red_circle_rgba(32, soft_edge=True)
    spec = PipelineSpec(
        algorithm_id=None,
        palette=None,
        pre_effects=[EffectInstance("posterize", {"levels": 4})],
        post_effects=[EffectInstance("noise", {"amount": 0.05})],
    )
    out = render(src, spec)
    assert out.shape == (32, 32, 4)
    assert np.all(out[src[:, :, 3] <= 1e-4] == 0)
    assert np.all(out[src[:, :, 3] > 0.99, 3] == 255)


def _gray_gradient(height: int = 24, width: int = 48) -> np.ndarray:
    """Build a float32 (height, width, 3) horizontal grey gradient from 0 to 1."""
    ramp = np.linspace(0.0, 1.0, width, dtype=np.float32)[None, :]
    return np.ascontiguousarray(np.broadcast_to(ramp[:, :, None], (height, width, 3)).copy())


def test_render_rgba_keeps_intermediate_grey_levels() -> None:
    """render_rgba returns the uint8 frame as-is: mid greys survive as ~128, not crushed to 255."""
    src = _gray_gradient()
    spec = PipelineSpec(algorithm_id="floyd_steinberg", palette=GRAY_PALETTE)

    out = render_rgba(src, spec)
    rgb = render(src, spec)
    assert out.dtype == np.uint8 and out.shape == (24, 48, 4)
    np.testing.assert_array_equal(out[:, :, :3], rgb)
    assert np.all(out[:, :, 3] == 255)
    assert np.any(out[:, :, :3] == 128)

    palette = np.array(
        [[0.0, 0.0, 0.0], [128 / 255.0] * 3, [1.0, 1.0, 1.0]], dtype=np.float32
    )
    out_pal = render_with_palette_rgba(src, spec, palette)
    assert out_pal.dtype == np.uint8 and out_pal.shape == (24, 48, 4)
    assert np.any(out_pal[:, :, :3] == 128)
    np.testing.assert_array_equal(out_pal[:, :, :3], render_with_palette(src, spec, palette))
    assert np.all(out_pal[:, :, 3] == 255)

    # A flat mid grey maps to the 128 palette entry exactly.
    flat = np.full((8, 8, 3), 0.5, dtype=np.float32)
    out_flat = render_rgba(flat, spec)
    assert np.all(out_flat[:, :, :3] == 128)
    assert np.all(out_flat[:, :, 3] == 255)


def test_glyph_ramp_transparent_bg_on_rgb_stays_3_channels() -> None:
    """Retrocompat: an RGB source with bg='transparent' stays (H, W, 3); render_rgba gives 4."""
    rng = np.random.default_rng(7)
    rgb = np.ascontiguousarray(rng.random((16, 24, 3), dtype=np.float32))
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=BW_PALETTE,
        renderer="glyph_ramp",
        renderer_style={"bg": "transparent"},
    )
    out_rgb = render(rgb, spec)
    out_rgba = render_rgba(rgb, spec)
    out_preserve = render(rgb, spec, preserve_alpha=True)
    assert out_rgb.shape == (16, 24, 3) and out_rgb.dtype == np.uint8
    assert out_rgba.shape == (16, 24, 4)
    assert out_preserve.shape == (16, 24, 4)
    np.testing.assert_array_equal(out_preserve, out_rgba)
    # The 3-channel output is the RGBA one flattened over white (pre-RGBA parity).
    flat = color.to_rgb8(color.flatten_rgba(out_rgba.astype(np.float32) / 255.0, (1.0, 1.0, 1.0)))
    assert np.all(np.abs(out_rgb.astype(np.int16) - flat.astype(np.int16)) <= 1)


def test_dbs_red_band_on_transparent_has_no_halo() -> None:
    """DBS masks the raw error before the Gaussian blur: no halo, hidden RGB never read."""
    size = 40
    band = np.zeros((size, size, 4), dtype=np.float32)
    band[:, 12:28, 0] = 1.0
    band[:, 12:28, 3] = 1.0
    band[:, 11, 0] = 1.0
    band[:, 11, 3] = 0.5
    band[:, 28, 0] = 1.0
    band[:, 28, 3] = 0.5
    hidden = np.zeros((size, size, 4), dtype=np.float32)
    hidden[:, :, 3] = band[:, :, 3]
    hidden[:, :, :3] = np.where(
        band[:, :, 3:4] > 0, band[:, :, :3], np.array([0.9, 0.8, 0.7], dtype=np.float32)
    )
    spec = PipelineSpec(
        algorithm_id="direct_binary_search",
        palette=RED_PALETTE,
        algorithm_params={"iterations": 2, "radius": 2, "strength": 1.0},
    )
    out_band = render(np.ascontiguousarray(band), spec)
    out_hidden = render(np.ascontiguousarray(hidden), spec)
    np.testing.assert_array_equal(out_band, out_hidden)
    transparent = band[:, :, 3] <= 1e-4
    assert np.all(out_band[transparent] == 0)
    edge = (band[:, :, 3] > 1e-4) & (band[:, :, 3] < 0.99)
    assert np.all(out_band[edge, 0] == 255)
    assert np.all(out_band[edge, 1] == 0) and np.all(out_band[edge, 2] == 0)
    # The border red rate is the one of a full opaque red band.
    opaque = np.zeros((size, size, 3), dtype=np.float32)
    opaque[:, 12:28, 0] = 1.0
    out_opaque = render(opaque, spec)
    rate_rgba = float(np.mean(out_band[:, 12:28, 0] == 255))
    rate_rgb = float(np.mean(out_opaque[:, 12:28, 0] == 255))
    assert rate_rgba == rate_rgb == 1.0


@pytest.mark.parametrize("threshold", [0.0, -0.1])
def test_alpha_threshold_zero_keeps_alpha_zero_transparent(threshold: float) -> None:
    """threshold 0 or negative: alpha == 0 stays transparent instead of becoming opaque."""
    src = _alpha_ramp_rgba(8, 16)
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=BW_PALETTE,
        alpha_mode="threshold",
        alpha_threshold=threshold,
    )
    out = render(src, spec)
    assert np.all(out[src[:, :, 3] <= 1e-4, 3] == 0)
    assert np.all(out[src[:, :, 3] > 0.99, 3] == 255)


@pytest.mark.parametrize("threshold", [float("nan"), float("inf"), -float("inf")])
def test_alpha_threshold_not_finite_raises(threshold: float) -> None:
    """A NaN or infinite alpha_threshold is a ValueError, not an invisible render."""
    src = _alpha_ramp_rgba(8, 16)
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=BW_PALETTE,
        alpha_mode="threshold",
        alpha_threshold=threshold,
    )
    with pytest.raises(ValueError, match="alpha_threshold"):
        render(src, spec)


def test_glyph_ramp_transparent_bg_respects_rgba_silhouette() -> None:
    """glyph_ramp bg='transparent' on an RGBA source: cells outside the silhouette are holes."""
    src = _red_circle_rgba(32)
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=BW_PALETTE,
        renderer="glyph_ramp",
        renderer_style={"bg": "transparent"},
    )
    out = render(src, spec)
    assert out.shape == (32, 32, 4)
    outside = src[:, :, 3] <= 1e-4
    assert np.all(out[outside, 3] == 0)
    assert np.all(out[outside] == 0)


def test_braille_white_circle_has_no_black_parasite_dots() -> None:
    """Transparent sub-points take the lightest palette entry: no black dot in the void."""
    size = 48
    yy, xx = np.mgrid[0:size, 0:size].astype(np.float32)
    dist = np.hypot(xx - 23.5, yy - 23.5)
    alpha = np.clip(14.0 + 1.0 - dist, 0.0, 1.0).astype(np.float32)
    src = np.zeros((size, size, 4), dtype=np.float32)
    src[:, :, :3] = np.where(alpha[:, :, None] > 0.0, 1.0, 0.0)
    src[:, :, 3] = alpha
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg", palette=BW_PALETTE, pixel_size=4, renderer="braille"
    )
    out = render(np.ascontiguousarray(src), spec)
    assert out.shape == (size, size, 4)
    visible = out[:, :, 3] > 0
    assert np.all(out[:, :, :3][visible] == 255)
    hidden = src.copy()
    hidden[:, :, :3] = np.where(alpha[:, :, None] > 0.0, 1.0, 0.7)
    np.testing.assert_array_equal(out, render(np.ascontiguousarray(hidden), spec))


def test_pre_effects_ignore_hidden_rgb_under_alpha_zero() -> None:
    """Pre-effects on an RGBA source are invariant to the colour hidden under alpha == 0."""
    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=RED_PALETTE,
        pre_effects=[EffectInstance("posterize", {"levels": 4})],
    )
    out_black = render(_red_circle_rgba(32, hidden_rgb=(0.0, 0.0, 0.0)), spec)
    out_white = render(_red_circle_rgba(32, hidden_rgb=(1.0, 1.0, 1.0)), spec)
    np.testing.assert_array_equal(out_black, out_white)


def test_continuous_mode_resolves_and_validates_alpha() -> None:
    """Continuous mode applies alpha_mode to an RGBA source and validates it like any mode."""
    src = _alpha_ramp_rgba(16, 64)
    out_preserve = render(src, PipelineSpec(algorithm_id=None, palette=None))
    assert out_preserve.shape == (16, 64, 4)
    np.testing.assert_array_equal(out_preserve[:, :, 3], color.to_rgba8(src)[:, :, 3])

    for mode in ("threshold", "dither"):
        out = render(src, PipelineSpec(algorithm_id=None, palette=None, alpha_mode=mode))
        assert out.shape == (16, 64, 4)
        assert set(np.unique(out[:, :, 3])).issubset({0, 255})
    out_dither = render(src, PipelineSpec(algorithm_id=None, palette=None, alpha_mode="dither"))
    mean_ratio = float(np.mean(out_dither[:, :, 3] == 255))
    assert 0.42 <= mean_ratio <= 0.58

    with pytest.raises(ValueError, match="alpha_mode"):
        render(src, PipelineSpec(algorithm_id=None, palette=None, alpha_mode="bogus"))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="alpha_threshold"):
        render(
            src,
            PipelineSpec(
                algorithm_id=None, palette=None, alpha_mode="threshold",
                alpha_threshold=float("nan"),
            ),
        )


def test_nan_and_inf_alpha_are_sanitised() -> None:
    """NaN alpha becomes transparent, +inf clamps to opaque, and no NaN reaches the output."""
    src = _alpha_ramp_rgba(8, 16)
    src[0, 0, 3] = float("nan")
    src[0, 0, :3] = 1.0
    src[1, 1, 3] = float("inf")
    out = render(src, PipelineSpec(algorithm_id="floyd_steinberg", palette=BW_PALETTE))
    assert not np.isnan(out.astype(np.float32)).any()
    assert out[0, 0, 3] == 0 and np.all(out[0, 0, :3] == 0)
    assert out[1, 1, 3] == 255


def test_preset_round_trips_carry_alpha_mode_and_threshold() -> None:
    """v2 (presets) and v3 (preset) round trips keep alpha_mode/alpha_threshold."""
    import json

    spec = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=BW_PALETTE,
        alpha_mode="dither",
        alpha_threshold=0.75,
    )
    assert presets.from_json(presets.to_json(spec)) == spec

    v3 = preset_v3.from_pipeline_spec(spec)
    rebuilt = preset_v3.to_pipeline_spec(v3)
    assert rebuilt.alpha_mode == "dither"
    assert rebuilt.alpha_threshold == 0.75
    pipeline_json = json.loads(preset_v3.to_json(v3))["pipeline"]
    assert pipeline_json["alpha_mode"] == "dither"
    assert pipeline_json["alpha_threshold"] == 0.75

    # Defaults stay out of the v3 pipeline section, so shipped presets stay byte-stable.
    default_v3 = preset_v3.from_pipeline_spec(
        PipelineSpec(algorithm_id="floyd_steinberg", palette=BW_PALETTE)
    )
    assert "alpha_mode" not in json.loads(preset_v3.to_json(default_v3))["pipeline"]
    assert "alpha_threshold" not in json.loads(preset_v3.to_json(default_v3))["pipeline"]

    with pytest.raises(ValueError, match="alpha_mode"):
        presets.from_json('{"algorithm_id": "floyd_steinberg", "alpha_mode": "bogus"}')
    with pytest.raises(ValueError, match="alpha_threshold"):
        presets.from_json('{"algorithm_id": "floyd_steinberg", "alpha_threshold": NaN}')
    with pytest.raises(ValueError, match="alpha_mode"):
        preset_v3.to_pipeline_spec(
            preset_v3.from_json('{"version": 3, "pipeline": {"alpha_mode": "bogus"}}')
        )


def test_yliluoma2_direct_call_ignores_hidden_rgb() -> None:
    """Even a direct yliluoma2 call with _alpha_mask never reads the RGB under alpha == 0."""
    palette = np.array(
        [[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [1.0, 1.0, 1.0]], dtype=np.float32
    )
    src = _red_circle_rgba(24)
    mask = src[:, :, 3]
    params = {"slots": 64, "strength": 1.0, "_alpha_mask": mask}
    out_a = yliluoma2(np.ascontiguousarray(src[:, :, :3]), palette, params)
    other = _red_circle_rgba(24, hidden_rgb=(0.9, 0.8, 0.7))
    out_b = yliluoma2(np.ascontiguousarray(other[:, :, :3]), palette, params)
    np.testing.assert_array_equal(out_a, out_b)
    assert np.all(out_a[mask <= 1e-4] == 0)


def test_quantise_key_varies_on_alpha_only_when_rgba() -> None:
    """In pure RGB mode alpha_mode/alpha_threshold do not split the quantise cache."""
    rgb = np.zeros((8, 8, 3), dtype=np.float32)
    rgba = np.zeros((8, 8, 4), dtype=np.float32)
    rgba[:, :, 3] = 1.0

    def key(src, **overrides):
        spec = PipelineSpec(algorithm_id="floyd_steinberg", palette=BW_PALETTE, **overrides)
        return quantise_key(prepare_key(src, spec, None), spec)

    assert key(rgb) == key(rgb, alpha_mode="dither", alpha_threshold=0.9)
    assert key(rgba) != key(rgba, alpha_mode="dither", alpha_threshold=0.9)
