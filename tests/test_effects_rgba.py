"""Tests for Lot R3: native premultiplied RGBA support across all 22 effects and mask.apply."""

from __future__ import annotations

import numpy as np
import pytest

import lattice.dither  # noqa: F401
import lattice.effects  # noqa: F401
from lattice import mask
from lattice.pipeline import EffectInstance, PipelineSpec, render
from lattice.registry import get_effect, list_effects, resolve_params

# Effects whose RGBA path must match the RGB path exactly on an opaque frame, not just
# within a rendering tolerance: they run entirely in premultiplied space and divide the
# alpha back out with no other conversion.
STRICT_PARITY = (
    "feedback",
    "echo",
    "bytemosh",
    "rgb_shift",
    "channel_shift",
    "chromatic_aberration",
    "glow",
    "gaussian_blur",
)


def _circle_rgba(
    size: int = 48,
    *,
    rgb: tuple[float, float, float] = (1.0, 0.0, 0.0),
    soft_edge: bool = True,
) -> np.ndarray:
    """Build a float32 (size, size, 4) coloured circle on a transparent background."""
    yy, xx = np.mgrid[0:size, 0:size].astype(np.float32)
    cy = (size - 1) / 2.0
    cx = (size - 1) / 2.0
    radius = size * 0.28
    dist = np.hypot(xx - cx, yy - cy)
    if soft_edge:
        alpha = np.clip(radius + 1.5 - dist, 0.0, 1.0).astype(np.float32)
    else:
        alpha = (dist <= radius).astype(np.float32)
    out = np.zeros((size, size, 4), dtype=np.float32)
    active = alpha > 0.0
    out[active, 0] = rgb[0]
    out[active, 1] = rgb[1]
    out[active, 2] = rgb[2]
    out[:, :, 3] = alpha
    return np.ascontiguousarray(out, dtype=np.float32)


def _opaque(rgba: np.ndarray) -> np.ndarray:
    """Return the same colour frame with every alpha forced to 1.0."""
    out = np.array(rgba, dtype=np.float32, copy=True)
    out[:, :, 3] = 1.0
    return np.ascontiguousarray(out, dtype=np.float32)


def _params(effect_id: str, overrides: dict | None = None) -> dict:
    """Return the resolved starter parameters of an effect, with overrides applied."""
    info = get_effect(effect_id)
    params = resolve_params(info.params, info.starter)
    if overrides:
        params.update(overrides)
    return params


def _run(effect_id: str, img: np.ndarray, params: dict, seed: int = 0) -> np.ndarray:
    """Run an effect with a fresh seeded generator."""
    info = get_effect(effect_id)
    return info.fn(img, resolve_params(info.params, params), np.random.default_rng(seed))


def test_every_registered_effect_declares_rgba_support() -> None:
    """Every registered effect supports native RGBA directly.

    Lot R3 registered 22 of them; the check is the floor and the flag, not the count, so a
    later effect cannot join without declaring how it carries transparency.
    """
    effects = list_effects()
    assert len(effects) >= 22
    missing = [e.id for e in effects if not getattr(e.fn, "_supports_rgba", False)]
    assert missing == []


@pytest.mark.parametrize("effect_id", [e.id for e in list_effects()])
def test_every_effect_accepts_rgba_and_rgb_cleanly(effect_id: str) -> None:
    """Every effect accepts both (H, W, 3) and (H, W, 4), stays in [0, 1] with no NaN/Inf."""
    params = _params(effect_id)
    src_rgba = _circle_rgba(48, rgb=(1.0, 0.2, 0.1), soft_edge=True)
    src_rgb = np.ascontiguousarray(src_rgba[:, :, :3])

    out_rgba = _run(effect_id, src_rgba, params, seed=42)
    out_rgb = _run(effect_id, src_rgb, params, seed=42)

    assert out_rgb.shape == src_rgb.shape
    assert out_rgb.dtype == np.float32
    assert out_rgba.shape == src_rgba.shape
    assert out_rgba.dtype == np.float32
    assert np.all(np.isfinite(out_rgba))
    assert float(out_rgba.min()) >= 0.0
    assert float(out_rgba.max()) <= 1.0


@pytest.mark.parametrize("effect_id", [e.id for e in list_effects()])
def test_opaque_rgba_matches_rgb(effect_id: str) -> None:
    """On an opaque frame the RGBA path reproduces the RGB render, with alpha kept at 1.

    The comparison is against the clipped RGB output because ``ntsc`` deliberately keeps
    its demodulation overshoot unclipped and the safe unpremultiply clips it: that clip
    is the only legitimate divergence. The alpha stays exactly 1 everywhere, except the
    CRT corners where a curvature warps the frame outside the tube.
    """
    params = _params(effect_id)
    src = _opaque(_circle_rgba(48, rgb=(1.0, 0.2, 0.1), soft_edge=True))

    out_rgba = _run(effect_id, src, params, seed=42)
    out_rgb = _run(effect_id, np.ascontiguousarray(src[:, :, :3]), params, seed=42)

    tolerance = 1e-6 if effect_id in STRICT_PARITY else 1e-3
    np.testing.assert_allclose(
        out_rgba[:, :, :3], np.clip(out_rgb, 0.0, 1.0), atol=tolerance, rtol=0,
        err_msg=f"{effect_id} diverges between the opaque RGBA and RGB paths",
    )
    np.testing.assert_allclose(
        out_rgba[:, :, 3], np.ones(src.shape[:2], dtype=np.float32), atol=1e-6, rtol=0,
        err_msg=f"{effect_id} lost opacity on an opaque frame",
    )


@pytest.mark.parametrize(
    "effect_id,params",
    [
        ("gaussian_blur", {"radius": 3.0}),
        ("sharpen", {"amount": 1.5, "radius": 1.0}),
        ("glow", {"threshold": 0.4, "radius": 4.0, "intensity": 1.5}),
        ("echo", {"count": 3, "offset_x": 4, "offset_y": 2, "decay": 0.7, "colour_fade": 0.0}),
        ("feedback", {"transform": "translate", "amount": 4.0, "iterations": 3, "decay": 0.8}),
        ("displace", {"amount": 8.0, "mode": "luma"}),
        ("tile_mirror", {"tile_w": 24, "tile_h": 24}),
    ],
)
def test_no_dark_or_white_halo_on_red_sprite(effect_id: str, params: dict) -> None:
    """Semi-transparent borders of a pure red sprite keep pure red RGB (no dark/white halo)."""
    full_params = _params(effect_id, params)
    src = _circle_rgba(48, rgb=(1.0, 0.0, 0.0), soft_edge=True)

    out = _run(effect_id, src, full_params, seed=7)
    border = (out[:, :, 3] > 0.1) & (out[:, :, 3] < 0.9)
    assert np.any(border), f"{effect_id} produced no semi-transparent border pixels"
    assert float(out[border, 0].min()) > 0.85, f"{effect_id} dark halo: {out[border, 0].min()}"
    assert float(out[border, 1].max()) < 0.05, f"{effect_id} white halo G: {out[border, 1].max()}"
    assert float(out[border, 2].max()) < 0.05, f"{effect_id} white halo B: {out[border, 2].max()}"


def test_glow_spills_luminous_alpha_into_transparent_region() -> None:
    """Glow creates a semi-transparent luminous halo outside the original silhouette."""
    src = _circle_rgba(48, rgb=(1.0, 0.2, 0.0), soft_edge=False)
    out = _run(
        "glow", src, {"threshold": 0.3, "radius": 4.0, "intensity": 1.5}
    )
    outside = src[:, :, 3] == 0.0
    halo_outside = outside & (out[:, :, 3] > 0.05)
    assert np.any(halo_outside)
    # Halo colour stays warm red/orange, never dark grey.
    assert float(out[halo_outside, 0].min()) > 0.85


def test_mask_apply_premultiplied_rgba_no_halo() -> None:
    """mask.apply blends RGBA premultiplied so a 50% mix of red and transparent has no halo."""
    src = np.zeros((16, 16, 4), dtype=np.float32)
    src[:, :, 0] = 1.0
    src[:, :, 3] = 1.0
    eff = np.zeros((16, 16, 4), dtype=np.float32)
    plane = np.full((16, 16), 0.5, dtype=np.float32)

    out = mask.apply(src, eff, mask=plane)
    assert out.shape == (16, 16, 4)
    np.testing.assert_allclose(out[:, :, 0], 1.0, atol=1e-5)
    np.testing.assert_allclose(out[:, :, 1], 0.0, atol=1e-5)
    np.testing.assert_allclose(out[:, :, 2], 0.0, atol=1e-5)
    np.testing.assert_allclose(out[:, :, 3], 0.5, atol=1e-5)

    # Zero mask keeps source unchanged even when effect holds NaN.
    bad = np.full((16, 16, 4), np.nan, dtype=np.float32)
    zero_mask = np.zeros((16, 16), dtype=np.float32)
    kept = mask.apply(src, bad, mask=zero_mask)
    np.testing.assert_array_equal(kept, src)


def test_pipeline_rgba_post_effects_chain() -> None:
    """End-to-end pipeline chain with RGBA + pixel_sort + glow + rgb_shift stays clean."""
    src = _circle_rgba(48, rgb=(1.0, 0.1, 0.1), soft_edge=True)
    spec = PipelineSpec(
        algorithm_id=None,
        palette=None,
        post_effects=[
            EffectInstance("glow", {"threshold": 0.4, "radius": 3.0, "intensity": 1.2}),
            EffectInstance("rgb_shift", {"r_x": 3, "r_y": 0, "b_x": -3, "b_y": 0}),
        ],
    )
    out = render(src, spec)
    assert out.shape == (48, 48, 4)
    assert out.dtype == np.uint8
    assert out[0, 0, 3] == 0
    assert np.any(out[:, :, 3] > 200)


# --------------------------------------------------------------------------------------
# B1: feedback in premultiplied RGBA
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("blend", ["add", "max", "screen"])
def test_feedback_opaque_parity_for_every_blend(blend: str) -> None:
    """The alpha plane never enters the normalisation peak: opaque RGBA equals RGB exactly."""
    src = _opaque(_circle_rgba(48, rgb=(0.9, 0.4, 0.2), soft_edge=True))
    params = {
        "transform": "translate",
        "amount": 6.0,
        "iterations": 4,
        "decay": 0.8,
        "blend": blend,
        "mix": 1.0,
    }
    out_rgba = _run("feedback", src, params, seed=3)
    out_rgb = _run("feedback", np.ascontiguousarray(src[:, :, :3]), params, seed=3)

    np.testing.assert_array_equal(out_rgba[:, :, :3], out_rgb)
    np.testing.assert_array_equal(out_rgba[:, :, 3], np.ones(src.shape[:2], dtype=np.float32))


@pytest.mark.parametrize("blend", ["add", "max", "screen"])
def test_feedback_leaves_red_trails_on_transparent(blend: str) -> None:
    """A drifting loop carries red coverage outside the silhouette, never a dark hole."""
    src = _circle_rgba(48, rgb=(1.0, 0.0, 0.0), soft_edge=False)
    params = {
        "transform": "translate",
        "amount": 8.0,
        "iterations": 4,
        "decay": 0.85,
        "blend": blend,
        "mix": 1.0,
        "direction": 0.0,
    }
    out = _run("feedback", src, params, seed=1)
    outside = src[:, :, 3] == 0.0
    trail = outside & (out[:, :, 3] > 0.05)
    assert np.any(trail), f"{blend} left no trail outside the silhouette"
    assert float(out[trail, 0].min()) > 0.85, f"{blend} trail is dark: {out[trail, 0].min()}"
    assert float(out[trail, 1].max()) < 0.05
    assert float(out[trail, 2].max()) < 0.05


def test_feedback_never_reinjects_hidden_colour_under_transparent_pixels() -> None:
    """A hole is refilled from the source only where the source itself carries ink."""
    src = _circle_rgba(48, rgb=(1.0, 0.0, 0.0), soft_edge=True)
    # Hidden green under fully transparent pixels: it must never appear in the output.
    hidden = src[:, :, 3] <= 0.0
    src[hidden, 1] = 1.0
    out = _run(
        "feedback", src,
        {"transform": "translate", "amount": -10.0, "iterations": 6, "decay": 0.9, "mix": 1.0},
        seed=5,
    )
    transparent_out = out[:, :, 3] <= 1e-4
    assert float(out[transparent_out, 1].max(initial=0.0)) <= 1e-6


# --------------------------------------------------------------------------------------
# B2: byte moshing must not shred the alpha byte into the colour lanes
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("operation", ["swap", "shift", "interpret", "drift"])
def test_bytemosh_keeps_opaque_images_opaque(operation: str) -> None:
    """Mosh 4-byte pixels without mixing RGB and A: no transparent hole in an opaque image."""
    values = np.linspace(0.0, 1.0, 48 * 48 * 3, dtype=np.float32).reshape(48, 48, 3)
    src = np.ascontiguousarray(
        np.concatenate([values, np.ones((48, 48, 1), dtype=np.float32)], axis=2)
    )
    params = {"amount": 1.0, "operation": operation, "stride": 40, "offset": 10, "seed": 4}
    out = _run("bytemosh", src, params, seed=4)

    np.testing.assert_array_equal(out[:, :, 3], np.ones((48, 48), dtype=np.float32))


@pytest.mark.parametrize("operation", ["swap", "shift", "interpret", "drift"])
def test_bytemosh_opaque_parity_is_exact(operation: str) -> None:
    """Premultiplied colours and replicated alpha moshed alike reproduce the RGB output."""
    values = np.linspace(0.0, 1.0, 32 * 32 * 3, dtype=np.float32).reshape(32, 32, 3)
    src = np.ascontiguousarray(
        np.concatenate([values, np.ones((32, 32, 1), dtype=np.float32)], axis=2)
    )
    params = {"amount": 0.75, "operation": operation, "stride": 30, "offset": 5, "seed": 9}
    out_rgba = _run("bytemosh", src, params, seed=9)
    out_rgb = _run("bytemosh", np.ascontiguousarray(src[:, :, :3]), params, seed=9)

    np.testing.assert_array_equal(out_rgba[:, :, :3], out_rgb)


def test_bytemosh_two_dimensional_grey_keeps_the_three_channel_path() -> None:
    """A 2-D grey raster is still moshed with 3-byte windows, as before Lot R3."""
    grey = np.linspace(0.0, 1.0, 40 * 60, dtype=np.float32).reshape(40, 60)
    params = {"amount": 1.0, "operation": "swap", "stride": 20, "offset": 0, "seed": 2}
    out = _run("bytemosh", grey, params, seed=2)
    assert out.shape == grey.shape
    assert out.dtype == np.float32
    assert not np.array_equal(out, grey)


# --------------------------------------------------------------------------------------
# B3: channel shifting must not paint an opaque black fringe outside the silhouette
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "effect_id,params",
    [
        ("rgb_shift", {"r_x": 6, "r_y": 0, "b_x": -6, "b_y": 0}),
        ("channel_shift", {"amount": 6.0, "mode": "translate", "channels": 0b101}),
        ("chromatic_aberration", {"amount": 8.0}),
    ],
)
def test_channel_shift_has_no_opaque_black_fringe_on_a_pure_red_circle(
    effect_id: str, params: dict
) -> None:
    """A blue plane shifted in from the void carries no light, so it claims no coverage."""
    src = _circle_rgba(48, rgb=(1.0, 0.0, 0.0), soft_edge=False)
    out = _run(effect_id, src, params)

    # No dark, opaque pixel anywhere: the only legitimate colour is the red ink.
    dark = (out[:, :, 3] > 0.1) & (out[:, :, :3].max(axis=2) < 0.1)
    assert np.count_nonzero(dark) == 0, effect_id
    # Wherever coverage exists, the colour is red, not black.
    covered = out[:, :, 3] > 0.1
    assert float(out[covered, 0].min(initial=1.0)) > 0.95, effect_id
    assert float(out[covered, 1].max(initial=0.0)) < 0.05
    assert float(out[covered, 2].max(initial=0.0)) < 0.05

    if effect_id != "chromatic_aberration":
        # The translate shifts really do drag red coverage outside the silhouette.
        outside = src[:, :, 3] == 0.0
        fringe = outside & (out[:, :, 3] > 0.2)
        assert np.any(fringe), f"{effect_id} produced no fringe outside the silhouette"


@pytest.mark.parametrize(
    "effect_id,params",
    [
        ("rgb_shift", {"r_x": 5, "r_y": 2, "b_x": -5, "b_y": -2}),
        ("channel_shift", {"amount": 5.0, "mode": "radial", "channels": 0b111}),
        ("chromatic_aberration", {"amount": 6.0}),
    ],
)
def test_channel_shift_opaque_parity(effect_id: str, params: dict) -> None:
    """On an opaque frame the coverage claims sum back to full opacity, exactly as RGB."""
    src = _opaque(_circle_rgba(48, rgb=(0.8, 0.6, 0.3), soft_edge=True))
    out_rgba = _run(effect_id, src, params)
    out_rgb = _run(effect_id, np.ascontiguousarray(src[:, :, :3]), params)

    np.testing.assert_array_equal(out_rgba[:, :, :3], out_rgb)
    np.testing.assert_array_equal(out_rgba[:, :, 3], np.ones(src.shape[:2], dtype=np.float32))


def test_channel_shift_keeps_white_fringes_clean() -> None:
    """On a white sprite every plane may claim coverage: fringes stay bright, never black."""
    src = _circle_rgba(48, rgb=(1.0, 1.0, 1.0), soft_edge=True)
    for effect_id, params in (
        ("rgb_shift", {"r_x": 6, "r_y": 0, "b_x": -6, "b_y": 0}),
        ("channel_shift", {"amount": 6.0, "mode": "translate", "channels": 0b101}),
        ("chromatic_aberration", {"amount": 8.0}),
    ):
        out = _run(effect_id, src, params)
        outside = src[:, :, 3] == 0.0
        fringe = outside & (out[:, :, 3] > 0.2)
        assert np.any(fringe), effect_id
        assert float(np.max(out[fringe, :3], axis=1).min()) > 0.5, effect_id


# --------------------------------------------------------------------------------------
# I1: CRT bloom must lift coverage, not blur alpha into a dark halo
# --------------------------------------------------------------------------------------


def test_crt_curvature_leaves_only_the_corners_transparent() -> None:
    """A curved tube transports alpha exactly: 1 inside the frame, 0 in the corners."""
    src = _opaque(_circle_rgba(48, rgb=(0.9, 0.4, 0.2), soft_edge=True))
    params = {"curvature": 0.5}
    out_rgba = _run("crt", src, params)
    out_rgb = _run("crt", np.ascontiguousarray(src[:, :, :3]), params)

    alpha = out_rgba[:, :, 3]
    assert float(alpha.min()) == 0.0
    assert float(alpha.max()) == 1.0
    assert set(np.unique(np.round(alpha, 3))) <= {0.0, 1.0}
    np.testing.assert_array_equal(alpha[0, 0], 0.0)
    np.testing.assert_array_equal(alpha[-1, -1], 0.0)
    visible = alpha > 1e-6
    np.testing.assert_array_equal(out_rgba[:, :, :3][visible], np.clip(out_rgb, 0.0, 1.0)[visible])


def test_crt_bloom_leaves_no_dark_halo_around_a_dark_blue_circle() -> None:
    """Blooming the colour only: a dark subject gains no opaque or dark halo outside."""
    src = _circle_rgba(48, rgb=(0.05, 0.05, 0.5), soft_edge=True)
    out = _run("crt", src, {"bloom": 1.0})
    outside = src[:, :, 3] == 0.0
    halo = outside & (out[:, :, 3] > 0.01)
    assert np.any(halo), "the bloom should still be visible outside the silhouette"
    dark = halo & (out[:, :, :3].max(axis=2) < 0.05)
    assert np.count_nonzero(dark) == 0


def test_crt_bloom_keeps_a_luminous_subject_bright_and_semi_transparent() -> None:
    """A bright subject blooms with real colour and lifted, still partial, coverage."""
    src = _circle_rgba(48, rgb=(1.0, 0.9, 0.7), soft_edge=False)
    out = _run("crt", src, {"bloom": 1.0})
    outside = src[:, :, 3] == 0.0
    halo = outside & (out[:, :, 3] > 0.05)
    assert np.any(halo)
    assert float(out[halo, :3].max(axis=1).min()) > 0.5
    assert float(out[halo, 3].max()) < 1.0


# --------------------------------------------------------------------------------------
# I2: echo must not turn an opaque subject translucent
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("decay", [0.3, 0.75])
def test_echo_keeps_an_opaque_frame_opaque(decay: float) -> None:
    """Colour fade dims the ghost colour, never its coverage: alpha stays exactly 1."""
    src = _opaque(_circle_rgba(48, rgb=(0.9, 0.5, 0.2), soft_edge=True))
    out = _run(
        "echo", src,
        {"count": 8, "decay": decay, "offset_x": 20, "offset_y": 6, "colour_fade": 0.8},
    )
    np.testing.assert_array_equal(out[:, :, 3], np.ones(src.shape[:2], dtype=np.float32))


def test_echo_fade_darkens_colour_not_coverage_on_a_transparent_sprite() -> None:
    """A ghost over the void keeps a covered alpha and a red hue, faded but never black."""
    src = _circle_rgba(48, rgb=(1.0, 0.0, 0.0), soft_edge=False)
    out = _run(
        "echo", src,
        {"count": 5, "decay": 0.6, "offset_x": 8, "offset_y": 0, "colour_fade": 0.5},
    )
    outside = src[:, :, 3] == 0.0
    trail = outside & (out[:, :, 3] > 0.05)
    assert np.any(trail)
    assert float(out[trail, 3].max()) < 1.0
    assert float(out[trail, 0].max()) > 0.5
    assert float(out[trail, 1].max()) < 0.05


# --------------------------------------------------------------------------------------
# I3: JPEG blocks must not eat the sprite edge through a transparent black background
# --------------------------------------------------------------------------------------


def test_jpeg_glitch_without_corruption_preserves_red_edges() -> None:
    """The colour under transparent pixels is extended, so JPEG cannot bleed black inward."""
    src = _circle_rgba(48, rgb=(1.0, 0.0, 0.0), soft_edge=True)
    out = _run("jpeg_glitch", src, {"quality": 80, "corruptions": 0})
    border = src[:, :, 3] > 0.0
    assert float(out[border, 0].min()) > 0.95
    np.testing.assert_array_equal(out[:, :, 3], src[:, :, 3])


# --------------------------------------------------------------------------------------
# I4: NTSC noise and sharpening must be weighted by coverage
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("params", [{"sharpening": 1.0}, {"luma_noise": 0.3}])
def test_ntsc_stays_bounded_on_semi_transparent_edges(params: dict) -> None:
    """No collapse to black and no explosion after unpremultiply on a grey 0.5 circle."""
    src = _circle_rgba(48, rgb=(0.5, 0.5, 0.5), soft_edge=True)
    out = _run("ntsc", src, params, seed=0)
    border = (src[:, :, 3] > 0.1) & (src[:, :, 3] < 0.9)
    assert np.any(border)
    assert float(out[border, :3].min()) > 0.05, float(out[border, :3].min())
    assert float(out[border, :3].max()) < 0.95, float(out[border, :3].max())


def test_ntsc_sharpening_leaves_a_flat_grey_untouched_at_the_edge() -> None:
    """A flat grey field must not be sharpened against the void: the border stays near 0.5."""
    src = _circle_rgba(48, rgb=(0.5, 0.5, 0.5), soft_edge=True)
    out = _run("ntsc", src, {"sharpening": 1.0}, seed=0)
    border = (src[:, :, 3] > 0.1) & (src[:, :, 3] < 0.9)
    np.testing.assert_allclose(out[border, :3], 0.5, atol=0.05)


# --------------------------------------------------------------------------------------
# pixel_sort: real parameters, free angle, alpha mass and spill
# --------------------------------------------------------------------------------------


def test_pixel_sort_transports_alpha_into_transparent_zone() -> None:
    """An arbitrary 37 degree sort is a permutation: alpha mass is kept, pixels spill out."""
    src = _circle_rgba(48, rgb=(1.0, 0.5, 0.2), soft_edge=False)
    params = {
        "black": 0.0,
        "brightness": 0.2,
        "white": 0.9,
        "direction": "angle",
        "angle": 37.0,
        "key": "luma",
    }
    out = _run("pixel_sort", src, params, seed=1)

    np.testing.assert_allclose(
        out[:, :, 3].sum(), src[:, :, 3].sum(), rtol=1e-6, atol=1e-4
    )
    outside = src[:, :, 3] == 0.0
    assert np.any(out[outside, 3] > 0.5)
    assert float(out.min()) >= 0.0
    assert float(out.max()) <= 1.0


def test_pixel_sort_opaque_parity_at_a_free_angle() -> None:
    """A permutation of whole pixels gives the same RGB on an opaque frame, alpha untouched."""
    src = _opaque(_circle_rgba(48, rgb=(1.0, 0.5, 0.2), soft_edge=False))
    params = {
        "black": 0.0,
        "brightness": 0.2,
        "white": 1.0,
        "direction": "angle",
        "angle": 37.0,
        "key": "hue",
    }
    out_rgba = _run("pixel_sort", src, params)
    out_rgb = _run("pixel_sort", np.ascontiguousarray(src[:, :, :3]), params)

    np.testing.assert_array_equal(out_rgba[:, :, :3], out_rgb)
    np.testing.assert_array_equal(out_rgba[:, :, 3], np.ones(src.shape[:2], dtype=np.float32))


@pytest.mark.parametrize(
    "effect_id", ["noise", "posterize", "scanlines", "recolor", "halftone_cmyk"]
)
def test_color_texture_effects_keep_transparent_background_clean(effect_id: str) -> None:
    """Color/texture effects do not paint opaque noise or dots into alpha == 0."""
    src = _circle_rgba(48, rgb=(0.8, 0.3, 0.2), soft_edge=False)
    out = _run(effect_id, src, _params(effect_id), seed=11)
    outside = src[:, :, 3] == 0.0
    assert np.all(out[outside] == 0.0)


def test_jpeg_glitch_preserves_textured_checkerboard_subject_with_alpha() -> None:
    """_extend_colour must keep sharp active pixels intact and only fill transparent ones."""
    src = np.zeros((48, 48, 4), dtype=np.float32)
    yy, xx = np.mgrid[0:48, 0:48]
    inside = (yy >= 8) & (yy < 40) & (xx >= 8) & (xx < 40)
    checker = (((yy // 4) + (xx // 4)) % 2 == 0).astype(np.float32)
    src[inside, 0] = checker[inside]
    src[inside, 1] = checker[inside]
    src[inside, 2] = checker[inside]
    src[inside, 3] = 1.0

    out = _run("jpeg_glitch", src, {"quality": 95, "corruptions": 0}, seed=0)
    assert float(out[inside, 0].std()) > 0.45
    assert float(np.abs(out[inside, :3] - src[inside, :3]).mean()) < 0.02
    assert np.all(out[~inside] == 0.0)


@pytest.mark.parametrize(
    "rgb,overrides",
    [
        ((1.0, 0.0, 0.0), {}),
        (
            (1.0, 0.0, 0.0),
            {"bloom": 1.0, "scanline_intensity": 1.0, "curvature": 0.0, "vignette": 0.0},
        ),
        (
            (0.1, 0.15, 0.4),
            {"bloom": 1.0, "scanline_intensity": 1.0, "curvature": 0.15, "vignette": 0.4},
        ),
    ],
)
def test_crt_halo_never_turns_into_dark_paint_under_scanlines_or_vignette(
    rgb: tuple[float, float, float], overrides: dict
) -> None:
    """Bloom-added halo alpha must shrink with dimmed RGB so CRT never paints dark fringes."""
    src = _circle_rgba(48, rgb=rgb, soft_edge=False)
    params = _params("crt", overrides)
    out = _run("crt", src, params, seed=0)
    outside = src[:, :, 3] == 0.0
    halo = outside & (out[:, :, 3] > 0.01)
    if np.any(halo):
        # Every pixel in the bloom halo must carry bright colour energy (not darkened paint).
        assert float(out[halo, :3].max(axis=1).min()) > 0.90


def test_channel_shift_smooth_near_black_no_salt_and_pepper() -> None:
    """Near-black pixels (1/255, 0, 0) must stay close to pure black (0, 0, 0) in coverage."""
    black = _circle_rgba(48, rgb=(0.0, 0.0, 0.0), soft_edge=False)
    near_black = _circle_rgba(48, rgb=(1.0 / 255.0, 0.0, 0.0), soft_edge=False)
    params = {"r_x": 6, "r_y": 0, "b_x": -6, "b_y": 0}
    out_black = _run("rgb_shift", black, params, seed=0)
    out_near = _run("rgb_shift", near_black, params, seed=0)
    ratio_black = float(out_black[:, :, 3].sum() / black[:, :, 3].sum())
    ratio_near = float(out_near[:, :, 3].sum() / near_black[:, :, 3].sum())
    assert abs(ratio_black - ratio_near) < 0.05


@pytest.mark.parametrize("effect_id", [e.id for e in list_effects()])
def test_fully_transparent_input_stays_finite_and_clean(effect_id: str) -> None:
    """Every effect handles a 100% transparent RGBA input cleanly without NaN or Inf."""
    src = np.zeros((32, 32, 4), dtype=np.float32)
    out = _run(effect_id, src, _params(effect_id), seed=3)
    assert out.shape == (32, 32, 4)
    assert out.dtype == np.float32
    assert np.all(np.isfinite(out))
    if effect_id != "wipe":
        assert float(out[:, :, 3].max()) == 0.0
