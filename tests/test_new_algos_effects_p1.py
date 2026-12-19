"""Tests for Lot P1.3A: procedural dithering, editorial effects and Oklab gradient maps.

The two new modules are imported here explicitly: P1.5 wires them into ``lattice.dither`` and
``lattice.effects``, and until then these tests are what proves they already honour the
contract on their own (shapes, dtype, ranges, strength, RGBA).
"""

from __future__ import annotations

import ast
import warnings
from pathlib import Path

import numpy as np
import pytest

import lattice.dither  # noqa: F401
import lattice.dither.procedural  # noqa: F401
import lattice.effects  # noqa: F401
import lattice.effects.editorial  # noqa: F401
from lattice import color
from lattice.dither import procedural
from lattice.dither._strength import ALPHA_EPS, ALPHA_KEY
from lattice.effects import editorial
from lattice.effects.editorial import _dilate, _edge_magnitude
from lattice.effects.recolor import (
    GRADIENT_MAPS,
    _oklab_to_srgb,
    _remap_gradient,
    _remap_gradient_oklab,
    recolor,
)
from lattice.registry import get_algorithm, get_effect, param_active, resolve_params

PROCEDURAL_IDS = (
    "interleaved_gradient_noise",
    "r2_sequence",
    "simplex_noise",
    "turing_pattern",
)
EDITORIAL_IDS = (
    "film_grain",
    "photocopy",
    "fluted_glass",
    "slit_scan",
    "anaglyph_3d",
    "pixel_outline",
)
EDITORIAL_PARAMS = {
    "film_grain": ("amount", "size", "halation", "monochrome", "seed"),
    "photocopy": ("threshold", "contrast", "toner_bleed", "dust", "seed"),
    "fluted_glass": ("flutes", "distortion", "angle", "frost"),
    "slit_scan": ("orientation", "position", "width", "curve"),
    "anaglyph_3d": ("offset", "angle", "mode"),
    "pixel_outline": ("thickness", "color_hex", "mode", "threshold"),
}
# Effects that leave the coverage exactly where it was: they recolour, they do not move pixels.
ALPHA_KEEPING = ("film_grain", "photocopy", "anaglyph_3d")
SHAPES = ((37, 23), (64, 64), (1, 5), (1, 1))
METRICS = ("srgb", "linear", "oklab", "lab2000")
CARD_GRADIENT_MAPS = (
    "thermal", "cyanotype", "riso_pink_blue", "acid_newsprint", "blueprint", "infrared",
    "sepia_print", "emerald_dusk", "synthwave", "cobalt_gold", "blood_moon", "forest_moss",
    "amber_slate", "ultraviolet", "peach_ink", "midnight_mint", "coral_navy",
    "monochrome_warm", "monochrome_cool", "neon_lime", "rust_cream", "arctic_ice",
    "copper_oxide", "solar_flare",
)


def _palettes() -> dict[int, np.ndarray]:
    """Return the K=2 and K=5 palettes of the contract checker."""
    return {
        2: np.array([[0.0, 0.0, 0.0], [1.0, 1.0, 1.0]], dtype=np.float32),
        5: np.array(
            [
                [0.0, 0.0, 0.0],
                [1.0, 0.0, 0.0],
                [0.0, 1.0, 0.0],
                [0.0, 0.0, 1.0],
                [1.0, 1.0, 1.0],
            ],
            dtype=np.float32,
        ),
    }


def _frames() -> list[tuple[str, np.ndarray]]:
    """Return the random, constant and flat frames every algorithm is checked on."""
    rng = np.random.default_rng(1234)
    frames = [(f"random {h}x{w}", rng.random((h, w, 3), dtype=np.float32)) for h, w in SHAPES]
    frames.append(("constant", np.full((16, 16, 3), 0.5, dtype=np.float32)))
    return frames


def _photo(height: int = 96, width: int = 128, seed: int = 3) -> np.ndarray:
    """Return a smooth coloured gradient with a bright blob, the frame the effects are tested on."""
    rng = np.random.default_rng(seed)
    ys, xs = np.mgrid[0:height, 0:width].astype(np.float32)
    across = xs / np.float32(max(width - 1, 1))
    down = ys / np.float32(max(height - 1, 1))
    img = np.stack([across, down, 1.0 - across], axis=2)
    img[height // 3 : height // 2, width // 3 : width // 2] = 0.95
    img = img + 0.05 * rng.standard_normal(img.shape, dtype=np.float32)
    return np.ascontiguousarray(np.clip(img, 0.0, 1.0), dtype=np.float32)


def _sticker(size: int = 48) -> np.ndarray:
    """Return a float32 (size, size, 4) coloured disc on a transparent background."""
    yy, xx = np.mgrid[0:size, 0:size].astype(np.float32)
    centre = (size - 1) / 2.0
    distance = np.hypot(xx - centre, yy - centre)
    alpha = np.clip(size * 0.3 + 1.0 - distance, 0.0, 1.0).astype(np.float32)
    out = np.zeros((size, size, 4), dtype=np.float32)
    out[alpha > 0.0, 0] = 0.9
    out[alpha > 0.0, 1] = 0.2
    out[alpha > 0.0, 2] = 0.15
    out[:, :, 3] = alpha
    return np.ascontiguousarray(out, dtype=np.float32)


def _run_algorithm(algorithm_id: str, img: np.ndarray, palette: np.ndarray, **params: object):
    """Run one algorithm through resolve_params, the way the pipeline calls it."""
    info = get_algorithm(algorithm_id)
    return info.fn(img.copy(), palette.copy(), resolve_params(info.params, params))


def _run_effect(effect_id: str, img: np.ndarray, seed: int = 0, **params: object) -> np.ndarray:
    """Run one effect on a copy of img with a fresh seeded generator."""
    info = get_effect(effect_id)
    resolved = resolve_params(info.params, params)
    return info.fn(img.copy(), resolved, np.random.default_rng(seed))


def _hex_rgb(code: str) -> np.ndarray:
    """Convert #RRGGBB to a float32 RGB triple."""
    digits = code.lstrip("#")
    return np.array([int(digits[i : i + 2], 16) / 255.0 for i in (0, 2, 4)], dtype=np.float32)


def _hex_ramp(name: str) -> np.ndarray:
    """Return the authored stops of one gradient map as an sRGB float32 ramp."""
    return np.stack([_hex_rgb(code) for code in GRADIENT_MAPS[name]])


# --------------------------------------------------------------------------------------
# Procedural algorithms
# --------------------------------------------------------------------------------------


def test_the_four_algorithms_are_registered_with_their_family_and_params() -> None:
    """Each id is registered once, in its family, with a strength knob and no duplicate param."""
    families = {
        "interleaved_gradient_noise": "ordered",
        "r2_sequence": "ordered",
        "simplex_noise": "ordered",
        "turing_pattern": "other",
    }
    for algorithm_id, family in families.items():
        info = get_algorithm(algorithm_id)
        assert info.family == family, algorithm_id
        ids = [spec.id for spec in info.params]
        assert ids.count("strength") == 1, algorithm_id
        strength = next(spec for spec in info.params if spec.id == "strength")
        assert (strength.kind, strength.min, strength.max, strength.default) == (
            "float",
            0.0,
            1.0,
            1.0,
        )
    assert [spec.id for spec in get_algorithm("interleaved_gradient_noise").params] == [
        "spread",
        "strength",
    ]
    assert [spec.id for spec in get_algorithm("r2_sequence").params] == ["spread", "strength"]
    assert [spec.id for spec in get_algorithm("simplex_noise").params] == [
        "scale",
        "spread",
        "seed",
        "strength",
    ]
    assert [spec.id for spec in get_algorithm("turing_pattern").params] == [
        "scale",
        "iterations",
        "contrast",
        "seed",
        "strength",
    ]


@pytest.mark.parametrize("algorithm_id", PROCEDURAL_IDS)
def test_shape_dtype_and_range_on_every_contracted_frame(algorithm_id: str) -> None:
    """Every shape and every palette size yields contiguous int32 indices inside [0, K)."""
    for label, img in _frames():
        for size, palette in _palettes().items():
            out = _run_algorithm(algorithm_id, img, palette)
            where = f"{algorithm_id} on {label}, K={size}"
            assert isinstance(out, np.ndarray), where
            assert out.dtype == np.int32, where
            assert out.shape == img.shape[:2], where
            assert int(out.min()) >= 0 and int(out.max()) < size, where


@pytest.mark.parametrize("algorithm_id", PROCEDURAL_IDS)
def test_the_field_is_deterministic_for_the_same_parameters(algorithm_id: str) -> None:
    """Two runs of the same parameters give identical bytes and leave the frame untouched."""
    img = _photo(37, 23)
    original = img.copy()
    first = _run_algorithm(algorithm_id, img, _palettes()[5])
    second = _run_algorithm(algorithm_id, img, _palettes()[5])
    assert np.array_equal(first, second), algorithm_id
    assert np.array_equal(img, original), algorithm_id


@pytest.mark.parametrize("algorithm_id", PROCEDURAL_IDS)
def test_strength_zero_reproduces_the_nearest_colour_map(algorithm_id: str) -> None:
    """strength=0 is the plain nearest-colour map, for every metric (CONTRACT §14)."""
    img = _photo(24, 18, seed=7)
    palette = _palettes()[5]
    for metric in METRICS:
        code = color.metric_code(metric)
        info = get_algorithm(algorithm_id)
        params = resolve_params(info.params, {"strength": 0.0})
        params["_color_metric"] = code
        got = info.fn(
            color.to_working_space(img, code), color.to_working_space(palette, code), params
        )
        expected = color.nearest_index(img, palette, metric)
        assert np.array_equal(got, expected), f"{algorithm_id} metric={metric}"


@pytest.mark.parametrize("algorithm_id", PROCEDURAL_IDS)
def test_a_transparent_pixel_gets_index_zero_without_leaking(algorithm_id: str) -> None:
    """The alpha mask clears the void, and the hidden colour under it never reaches the result."""
    low = _photo(32, 32, seed=11)
    alpha = np.zeros((32, 32), dtype=np.float32)
    alpha[8:24, 6:20] = 1.0
    alpha[10:12, 8:10] = 0.0
    high = low.copy()
    high[alpha <= ALPHA_EPS] = 1.0 - high[alpha <= ALPHA_EPS]
    palette = _palettes()[5]
    results = []
    for img in (low, high):
        info = get_algorithm(algorithm_id)
        params = resolve_params(info.params, {})
        params[ALPHA_KEY] = alpha
        results.append(info.fn(img, palette, params))
    assert np.array_equal(results[0], results[1]), algorithm_id
    assert np.all(results[0][alpha <= ALPHA_EPS] == 0), algorithm_id
    assert int(np.unique(results[0][alpha >= 1.0]).size) > 1, algorithm_id


def test_interleaved_gradient_noise_field_is_bounded_and_aperiodic() -> None:
    """The IGN field stays in [0, 1) and never repeats a small tile over the frame."""
    field = procedural._ign_field(64, 64)
    assert field.shape == (64, 64)
    assert field.dtype == np.float32
    assert float(field.min()) >= 0.0 and float(field.max()) < 1.0
    assert not np.array_equal(field[0:8, 0:8], field[8:16, 8:16])
    assert float(field.std()) > 0.2


def test_r2_field_is_uniform_and_has_no_period() -> None:
    """The R2 sequence covers [0, 1) evenly and does not tile the way a matrix does."""
    field = procedural._r2_field(64, 64)
    assert field.shape == (64, 64)
    assert float(field.min()) >= 0.0 and float(field.max()) < 1.0
    assert float(field.std()) > 0.2
    assert not np.array_equal(field[0:8, 0:8], field[8:16, 8:16])
    # Every eighth of the range is populated: no dead band, unlike a naive frac(x * k).
    counts = np.histogram(field, bins=8, range=(0.0, 1.0))[0]
    assert counts.min() > 0


def test_simplex_field_is_coherent_and_seeded() -> None:
    """Neighbouring pixels are closer than distant ones, and the seed drives the field."""
    first = procedural._simplex_field(48, 48, 8.0, 0)
    again = procedural._simplex_field(48, 48, 8.0, 0)
    other = procedural._simplex_field(48, 48, 8.0, 1)
    assert np.array_equal(first, again)
    assert not np.array_equal(first, other)
    assert float(first.min()) >= 0.0 and float(first.max()) <= 1.0
    neighbour = float(np.abs(np.diff(first, axis=1)).mean())
    distant = float(np.abs(first[:, 1:] - first[:, :-1][:, ::-1]).mean())
    assert neighbour < distant


def test_simplex_field_scale_changes_the_feature_size() -> None:
    """A larger scale smooths the field: finer features mean a larger gradient."""
    fine = procedural._simplex_field(48, 48, 2.0, 0)
    coarse = procedural._simplex_field(48, 48, 24.0, 0)
    fine_gradient = float(np.abs(np.diff(fine, axis=1)).mean())
    coarse_gradient = float(np.abs(np.diff(coarse, axis=1)).mean())
    assert fine_gradient > coarse_gradient


def test_turing_field_is_seeded_and_reacts_to_its_knobs() -> None:
    """The reaction-diffusion field is deterministic, and iterations, contrast and seed matter."""
    guide = np.full((32, 32), 0.5, dtype=np.float32)
    base = procedural._turing_field(32, 32, 4.0, 8, 0.5, 0, guide)
    assert np.array_equal(base, procedural._turing_field(32, 32, 4.0, 8, 0.5, 0, guide))
    assert base.shape == (32, 32)
    assert float(base.min()) >= 0.0 and float(base.max()) <= 1.0
    assert not np.array_equal(base, procedural._turing_field(32, 32, 4.0, 8, 0.5, 1, guide))
    assert not np.array_equal(base, procedural._turing_field(32, 32, 4.0, 20, 0.5, 0, guide))
    assert not np.array_equal(base, procedural._turing_field(32, 32, 4.0, 8, 1.0, 0, guide))


def test_turing_pattern_damps_the_pattern_in_the_highlights() -> None:
    """The same field pushes the shadows harder than the highlights, as the guide asks."""
    img = _photo(48, 48, seed=5)
    palette = _palettes()[2]
    info = get_algorithm("turing_pattern")
    params = resolve_params(info.params, {"strength": 1.0})
    out = info.fn(img, palette, params)
    guide = procedural._guide(img)
    dark = float(np.mean(out[guide < 0.5]))
    bright = float(np.mean(out[guide > 0.5]))
    assert dark <= bright


def test_the_turing_guide_reads_the_lightness_axis_of_a_perceptual_space() -> None:
    """In Oklab and CIELAB the guide is L, never the mean of L, a and b.

    The three channels are laid out so the channel mean falls while the lightness rises:
    reading the mean would run the guide backwards.
    """
    frame = np.zeros((1, 3, 3), dtype=np.float32)
    frame[0, :, 0] = [10.0, 30.0, 50.0]
    frame[0, :, 1] = [80.0, 40.0, 0.0]
    frame[0, :, 2] = [60.0, 30.0, 0.0]
    assert frame.mean(axis=2)[0, 0] > frame.mean(axis=2)[0, 2]
    for code in (color.METRIC_OKLAB, color.METRIC_LAB2000):
        guide = procedural._guide(frame, code=code)
        assert np.allclose(guide[0], [0.0, 0.5, 1.0], atol=1e-6), code
    assert not np.allclose(
        procedural._guide(frame), procedural._guide(frame, code=color.METRIC_LAB2000)
    )


def test_turing_pattern_follows_the_lightness_under_lab2000() -> None:
    """Under lab2000 the pattern still tracks the lightness, and the guide tracks L exactly."""
    img = _photo(48, 48, seed=9)
    img[:, :24] *= 0.2
    code = color.metric_code("lab2000")
    palette = _palettes()[2]
    info = get_algorithm("turing_pattern")
    params = resolve_params(info.params, {"strength": 1.0})
    params["_color_metric"] = code
    working = color.to_working_space(img, code)
    out = info.fn(working, color.to_working_space(palette, code), params)
    assert float(np.mean(out[:, :24] == 1)) < float(np.mean(out[:, 24:] == 1))
    guide = procedural._guide(working, code=code)
    correlation = float(np.corrcoef(working[:, :, 0].ravel(), guide.ravel())[0, 1])
    assert correlation > 0.99, correlation


RAMP_ALGORITHMS = ("interleaved_gradient_noise", "r2_sequence", "simplex_noise")
STRENGTH_STEPS = (0.0, 0.25, 0.5, 0.75, 1.0)


@pytest.mark.parametrize("algorithm_id", RAMP_ALGORITHMS)
def test_strength_is_applied_once_and_stays_monotone_on_a_two_colour_ramp(
    algorithm_id: str,
) -> None:
    """A black to white ramp keeps half the frame on white at every strength, monotonically.

    Scaling the amplitude and then blending toward the nearest map would apply the knob
    twice: half strength would answer like a much weaker setting than a quarter does.
    """
    palette = _palettes()[2]
    row = np.linspace(0.0, 1.0, 64, dtype=np.float32)
    ramp = np.ascontiguousarray(
        np.repeat(np.repeat(row.reshape(1, 64, 1), 64, axis=0), 3, axis=2), dtype=np.float32
    )
    fractions = [
        float(np.mean(_run_algorithm(algorithm_id, ramp, palette, strength=step) == 1))
        for step in STRENGTH_STEPS
    ]
    nearest = _run_algorithm(algorithm_id, ramp, palette, strength=0.0)
    assert np.array_equal(nearest, color.nearest_index(ramp, palette, "srgb")), algorithm_id
    assert abs(fractions[2] - 0.5) <= 0.02, fractions
    assert float(np.diff(fractions).min()) >= -0.01, fractions
    full = _run_algorithm(algorithm_id, ramp, palette, strength=1.0)
    assert float(np.mean(full != nearest)) > 0.05, algorithm_id


# --------------------------------------------------------------------------------------
# Editorial effects
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("effect_id", EDITORIAL_IDS)
def test_every_editorial_effect_is_registered_with_its_card_params(effect_id: str) -> None:
    """The id declares the documented parameters, each bounded, and supports native RGBA."""
    info = get_effect(effect_id)
    assert getattr(info.fn, "_supports_rgba", False), effect_id
    assert tuple(spec.id for spec in info.params) == EDITORIAL_PARAMS[effect_id], effect_id
    defaults = resolve_params(info.params, {})
    assert set(defaults) == set(EDITORIAL_PARAMS[effect_id]), effect_id
    for spec in info.params:
        if spec.kind in ("float", "int"):
            assert spec.min is not None and spec.max is not None, (effect_id, spec.id)
            assert spec.min <= spec.default <= spec.max, (effect_id, spec.id)
        elif spec.kind == "choice":
            assert spec.default in spec.choices, (effect_id, spec.id)


def test_editorial_defaults_match_the_card() -> None:
    """The registered defaults are the ones the card fixes, unit and all."""
    specs = {spec.id: spec for spec in get_effect("film_grain").params}
    assert (specs["amount"].default, specs["size"].default, specs["halation"].default) == (
        0.25,
        1.2,
        0.2,
    )
    assert specs["monochrome"].default is False
    photocopy = {spec.id: spec for spec in get_effect("photocopy").params}
    assert (photocopy["threshold"].default, photocopy["contrast"].default) == (0.5, 0.7)
    assert (photocopy["toner_bleed"].default, photocopy["dust"].default) == (0.25, 0.15)
    fluted = {spec.id: spec for spec in get_effect("fluted_glass").params}
    assert (fluted["flutes"].min, fluted["flutes"].max, fluted["flutes"].default) == (4, 120, 28)
    assert fluted["distortion"].default == 0.45
    slit = {spec.id: spec for spec in get_effect("slit_scan").params}
    assert slit["orientation"].choices == ("horizontal", "vertical")
    assert slit["curve"].choices == ("linear", "wave", "mirror")
    anaglyph = {spec.id: spec for spec in get_effect("anaglyph_3d").params}
    assert anaglyph["offset"].unit == "px" and anaglyph["offset"].default == 6.0
    assert anaglyph["mode"].choices == ("red_cyan", "dubois", "magenta_green")
    outline = {spec.id: spec for spec in get_effect("pixel_outline").params}
    assert outline["thickness"].unit == "px" and outline["thickness"].default == 1
    assert outline["color_hex"].choices == ("black", "white", "auto_dark", "auto_light")
    assert outline["mode"].choices == ("alpha", "edges")


@pytest.mark.parametrize("effect_id", EDITORIAL_IDS)
@pytest.mark.parametrize("shape", SHAPES)
def test_editorial_effects_keep_shape_dtype_and_range(
    effect_id: str, shape: tuple[int, int]
) -> None:
    """On RGB and on RGBA every shape comes back contiguous float32 inside [0, 1]."""
    height, width = shape
    rgb = _photo(height, width)
    sticker = _sticker(max(height, width))[:height, :width]
    for img in (rgb, sticker):
        out = _run_effect(effect_id, img)
        assert out.shape == img.shape, (effect_id, shape)
        assert out.dtype == np.float32, (effect_id, shape)
        assert out.flags["C_CONTIGUOUS"], (effect_id, shape)
        assert np.all(np.isfinite(out)), (effect_id, shape)
        assert float(out.min()) >= 0.0 and float(out.max()) <= 1.0, (effect_id, shape)


@pytest.mark.parametrize("effect_id", EDITORIAL_IDS)
def test_a_dirty_frame_comes_back_finite_and_quiet(effect_id: str) -> None:
    """NaN and +/-inf pixels never reach the output and never raise a RuntimeWarning."""
    dirty = np.array(
        [
            [[np.nan, 0.5, np.inf], [-np.inf, np.nan, 0.25]],
            [[0.0, 1.0, np.inf], [-np.inf, 0.5, np.nan]],
        ],
        dtype=np.float32,
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        out = _run_effect(effect_id, dirty)
    assert np.all(np.isfinite(out)), effect_id
    assert float(out.min()) >= 0.0 and float(out.max()) <= 1.0, effect_id


@pytest.mark.parametrize("effect_id", EDITORIAL_IDS)
def test_editorial_effects_are_deterministic_and_do_not_mutate(effect_id: str) -> None:
    """The same seed and parameters give the same bytes and leave the input alone."""
    img = _photo(48, 64)
    original = img.copy()
    first = _run_effect(effect_id, img, seed=4)
    second = _run_effect(effect_id, img, seed=4)
    assert np.array_equal(first, second), effect_id
    assert np.array_equal(img, original), effect_id


@pytest.mark.parametrize("effect_id", EDITORIAL_IDS)
def test_the_hidden_colour_under_a_transparent_pixel_stays_empty(effect_id: str) -> None:
    """No editorial effect paints colour under a pixel it keeps transparent."""
    low = _sticker(40)
    high = low.copy()
    high[:, :, :3] = np.clip(high[:, :, :3] + 0.4, 0.0, 1.0)
    for img in (low, high):
        out = _run_effect(effect_id, img)
        hidden = out[:, :, 3] <= ALPHA_EPS
        assert np.all(out[:, :, :3][hidden] == 0.0), effect_id


@pytest.mark.parametrize("effect_id", ALPHA_KEEPING)
def test_effects_that_do_not_move_pixels_keep_the_alpha_plane(effect_id: str) -> None:
    """A recolouring effect hands back the exact coverage it was given."""
    sticker = _sticker(40)
    out = _run_effect(effect_id, sticker)
    assert np.array_equal(out[:, :, 3], sticker[:, :, 3]), effect_id


# Every editorial effect, on the parameters where it reads the colour of the frame, plus the
# pixel_outline modes and inks, which read the coverage, the luminance edges or the subject.
HIDDEN_COLOUR_CASES: dict[str, tuple[str, dict[str, object]]] = {
    "film_grain": ("film_grain", {}),
    "photocopy": ("photocopy", {}),
    "fluted_glass": ("fluted_glass", {}),
    "slit_scan": ("slit_scan", {}),
    "anaglyph_3d": ("anaglyph_3d", {}),
    "pixel_outline_alpha": ("pixel_outline", {"mode": "alpha"}),
    "pixel_outline_edges": ("pixel_outline", {"mode": "edges", "threshold": 0.1}),
    "pixel_outline_auto_dark": (
        "pixel_outline",
        {"mode": "edges", "threshold": 0.1, "color_hex": "auto_dark"},
    ),
    "pixel_outline_auto_light": (
        "pixel_outline",
        {"mode": "edges", "threshold": 0.1, "color_hex": "auto_light"},
    ),
}

HIDDEN_FILLS = ("black", "white", "noise")


def _paint_hidden(img: np.ndarray, fill: str, seed: int = 7) -> np.ndarray:
    """Return a copy of img with the colour under its transparent pixels repainted."""
    out = img.copy()
    hidden = out[:, :, 3] <= 0.0
    if fill == "black":
        out[:, :, :3][hidden] = 0.0
    elif fill == "white":
        out[:, :, :3][hidden] = 1.0
    else:
        noise = np.random.default_rng(seed).random(out.shape, dtype=np.float32)[:, :, :3]
        out[:, :, :3][hidden] = noise[hidden]
    return out


@pytest.mark.parametrize("case", tuple(HIDDEN_COLOUR_CASES))
def test_no_editorial_effect_reads_the_colour_hidden_under_transparency(case: str) -> None:
    """Black, white or noise under alpha=0 leaves the visible frame bit for bit identical."""
    effect_id, params = HIDDEN_COLOUR_CASES[case]
    base = _sticker(40)
    outs = [_run_effect(effect_id, _paint_hidden(base, fill), **params) for fill in HIDDEN_FILLS]
    visible = outs[0][:, :, 3] > ALPHA_EPS
    for fill, out in zip(HIDDEN_FILLS[1:], outs[1:], strict=True):
        assert np.array_equal(out[:, :, :3][visible], outs[0][:, :, :3][visible]), (case, fill)
        assert np.array_equal(out[:, :, 3], outs[0][:, :, 3]), (case, fill)


def test_pixel_outline_edges_mode_ignores_the_void() -> None:
    """The edges of a sprite follow its coverage, never the colour stashed under the void.

    The threshold is dropped to 0.1 so the rim of the disc really is outlined: its
    premultiplied luminance step only reaches 0.23, under the 0.3 of the card default.
    """
    sticker = _sticker(40)
    plain = _run_effect("pixel_outline", sticker, mode="edges", threshold=0.1)
    noised = _run_effect(
        "pixel_outline", _paint_hidden(sticker, "noise"), mode="edges", threshold=0.1
    )
    assert np.array_equal(plain, noised)
    assert bool(np.any(plain[:, :, 3] > sticker[:, :, 3] + 1e-6))


@pytest.mark.parametrize("effect_id", EDITORIAL_IDS)
def test_every_effect_changes_the_frame_at_its_starter(effect_id: str) -> None:
    """The starter parameters are visible at once, not a neutral no-op."""
    info = get_effect(effect_id)
    assert info.starter, effect_id
    img = _photo(96, 128)
    out = info.fn(
        img.copy(), resolve_params(info.params, dict(info.starter)), np.random.default_rng(0)
    )
    assert float(np.abs(out - img).mean()) >= 0.01, effect_id


def test_film_grain_monochrome_shares_one_grain_across_the_channels() -> None:
    """Monochrome grain moves the three channels by the same amount; colour grain does not."""
    img = np.full((32, 32, 3), 0.5, dtype=np.float32)
    mono = _run_effect("film_grain", img, amount=0.8, monochrome=True, halation=0.0)
    colour = _run_effect("film_grain", img, amount=0.8, monochrome=False, halation=0.0)
    assert np.allclose(mono[:, :, 0], mono[:, :, 1]) and np.allclose(mono[:, :, 1], mono[:, :, 2])
    assert not np.array_equal(colour[:, :, 0], colour[:, :, 1])
    assert float(np.abs(mono - img).mean()) > 0.01


def test_film_grain_amount_zero_and_halation_zero_is_the_identity() -> None:
    """With nothing to add, the frame comes back untouched."""
    img = _photo(24, 32)
    out = _run_effect("film_grain", img, amount=0.0, halation=0.0)
    assert np.array_equal(out, img)


def test_film_grain_halation_tints_the_highlights_redder() -> None:
    """Halation adds red-orange light around a bright area, and nothing without it."""
    img = np.zeros((32, 32, 3), dtype=np.float32)
    img[14:18, 14:18] = 1.0
    plain = _run_effect("film_grain", img, amount=0.0, halation=0.0)
    halo = _run_effect("film_grain", img, amount=0.0, halation=1.0)
    assert np.array_equal(plain, img)
    red_gain = float((halo[:, :, 0] - img[:, :, 0]).mean())
    green_gain = float((halo[:, :, 1] - img[:, :, 1]).mean())
    assert red_gain > green_gain > 0.0


def test_photocopy_is_one_ink_on_paper() -> None:
    """The copy is monochrome and snaps to hard edges rather than a soft ramp."""
    img = _photo(64, 64)
    out = _run_effect("photocopy", img, contrast=1.0, toner_bleed=0.0, dust=0.0)
    assert np.allclose(out[:, :, 0], out[:, :, 1])
    assert np.allclose(out[:, :, 1], out[:, :, 2])
    values = out[:, :, 0]
    midway = float(np.mean((values > 0.05) & (values < 0.95)))
    assert midway < 0.05
    assert float(np.mean(values >= 0.95)) > 0.2


def test_photocopy_dust_is_seeded_and_visible() -> None:
    """Dust adds specks, and its seed decides where they land."""
    img = np.full((48, 48, 3), 0.0, dtype=np.float32)
    clean = _run_effect("photocopy", img, dust=0.0, toner_bleed=0.0)
    first = _run_effect("photocopy", img, dust=1.0, toner_bleed=0.0, seed=3)
    again = _run_effect("photocopy", img, dust=1.0, toner_bleed=0.0, seed=3)
    other = _run_effect("photocopy", img, dust=1.0, toner_bleed=0.0, seed=4)
    assert np.array_equal(first, again)
    assert not np.array_equal(first, other)
    assert float(np.abs(first - clean).mean()) > 0.0


def test_fluted_glass_distortion_and_frost_can_be_neutral() -> None:
    """No distortion and no frost is the identity; either one alone changes the frame."""
    img = _photo(37, 23)
    neutral = _run_effect("fluted_glass", img, distortion=0.0, frost=0.0)
    assert np.array_equal(neutral, img)
    assert not np.allclose(_run_effect("fluted_glass", img, distortion=0.6, frost=0.0), img)
    assert not np.allclose(_run_effect("fluted_glass", img, distortion=0.0, frost=1.0), img)


def test_fluted_glass_angle_rotates_the_flutes() -> None:
    """Turning the flutes changes which axis is refracted."""
    img = _photo(48, 64)
    flat = _run_effect("fluted_glass", img, flutes=20, distortion=0.6, angle=0.0, frost=0.0)
    turned = _run_effect("fluted_glass", img, flutes=20, distortion=0.6, angle=90.0, frost=0.0)
    assert not np.array_equal(flat, turned)
    per_column = float(np.abs(np.diff(flat, axis=1)).mean())
    per_row = float(np.abs(np.diff(turned, axis=0)).mean())
    assert per_column > 0.0 and per_row > 0.0


def test_fluted_glass_cuts_real_flutes_with_a_seam_at_every_joint() -> None:
    """Each flute refracts one way only, then the sample tears at the joint.

    A cosine profile would sweep back and forth inside a flute, so the steps down would show
    inside the flutes too. A reeded glass pushes the sample forward across the whole flute,
    and every step down is a joint, far steeper than any forward step.
    """
    width, flutes = 64, 8
    row = np.linspace(0.0, 1.0, width, dtype=np.float32)
    ramp = np.ascontiguousarray(
        np.repeat(np.repeat(row.reshape(1, width, 1), 8, axis=0), 3, axis=2), dtype=np.float32
    )
    out = _run_effect("fluted_glass", ramp, flutes=flutes, distortion=1.0, angle=0.0, frost=0.0)
    steps = np.diff(out[4, :, 0])
    forward = float(steps.max())
    tears = np.flatnonzero(steps < -2.0 * forward)
    assert tears.size == flutes - 1, tears
    for start, stop in zip(tears[:-1], tears[1:], strict=True):
        assert float(steps[start + 1 : stop].min()) > 0.0


def test_slit_scan_curves_and_positions_differ() -> None:
    """Linear, waving and mirrored envelopes, and two slit positions, all look different."""
    img = _photo(48, 64)
    linear = _run_effect("slit_scan", img, width=0.5, curve="linear", position=0.5)
    wave = _run_effect("slit_scan", img, width=0.5, curve="wave", position=0.5)
    mirror = _run_effect("slit_scan", img, width=0.5, curve="mirror", position=0.5)
    shifted = _run_effect("slit_scan", img, width=0.5, curve="linear", position=0.25)
    assert not np.array_equal(linear, wave)
    assert not np.array_equal(linear, mirror)
    assert not np.array_equal(linear, shifted)
    vertical = _run_effect("slit_scan", img, width=0.5, orientation="vertical")
    assert not np.array_equal(linear, vertical)


def test_anaglyph_modes_separate_the_eyes() -> None:
    """A zero offset is the identity, and each mode splits the channels its own way."""
    img = _photo(37, 23)
    assert np.array_equal(_run_effect("anaglyph_3d", img, offset=0.0), img)
    red_cyan = _run_effect("anaglyph_3d", img, offset=8.0, mode="red_cyan")
    dubois = _run_effect("anaglyph_3d", img, offset=8.0, mode="dubois")
    magenta = _run_effect("anaglyph_3d", img, offset=8.0, mode="magenta_green")
    for out in (red_cyan, dubois, magenta):
        assert out.shape == img.shape
        assert not np.allclose(out, img)
    assert not np.array_equal(red_cyan, dubois)
    assert not np.array_equal(red_cyan, magenta)
    turned = _run_effect("anaglyph_3d", img, offset=8.0, angle=90.0)
    assert not np.array_equal(red_cyan, turned)


def test_the_dubois_pair_is_the_published_one_and_keeps_neutrals_neutral() -> None:
    """The two matrices are Dubois's pair: their rows sum to one, so a grey stays grey.

    A flat frame samples the same pixel in both eyes whatever the offset, which puts the two
    matrices themselves under test instead of the early exit of a zero disparity.
    """
    eye_sum = editorial._DUBOIS_LEFT.sum(axis=1) + editorial._DUBOIS_RIGHT.sum(axis=1)
    assert np.allclose(eye_sum, 1.0, atol=2e-3), eye_sum
    grey = np.full((8, 8, 3), 0.5, dtype=np.float32)
    out = _run_effect("anaglyph_3d", grey, mode="dubois", offset=8.0)
    assert np.all(np.abs(out - 0.5) <= 1e-2), out[0, 0]
    white = np.ones((8, 8, 3), dtype=np.float32)
    lit = _run_effect("anaglyph_3d", white, mode="dubois", offset=8.0)
    assert np.all(np.abs(lit - 1.0) <= 1e-2), lit[0, 0]
    flat = _run_effect("anaglyph_3d", grey, mode="dubois", offset=0.0)
    assert np.all(np.abs(flat - 0.5) <= 1e-2)
    assert np.array_equal(_run_effect("anaglyph_3d", white, mode="dubois", offset=0.0), white)


def test_pixel_outline_rings_the_silhouette_and_grows_its_coverage() -> None:
    """In alpha mode the outline sits just outside the shape, in the requested ink."""
    sticker = _sticker(40)
    silhouette = sticker[:, :, 3] > 0.3
    out = _run_effect("pixel_outline", sticker, thickness=2, color_hex="black", threshold=0.3)
    assert np.all(out[:, :, 3] >= sticker[:, :, 3] - 1e-6)
    grown = out[:, :, 3] > 0.99
    assert int(grown.sum()) > int(silhouette.sum())
    added = (out[:, :, 3] > 0.99) & (sticker[:, :, 3] <= 0.05)
    assert bool(added.any())
    assert np.allclose(out[:, :, :3][added], 0.0)
    white = _run_effect("pixel_outline", sticker, thickness=1, color_hex="white")
    rim = (white[:, :, 3] > 0.99) & (sticker[:, :, 3] <= 0.05)
    assert bool(rim.any()) and np.allclose(white[:, :, :3][rim], 1.0)


def test_pixel_outline_auto_ink_follows_the_subject() -> None:
    """A derived ink is a darker or lighter shade of the silhouette colour."""
    sticker = _sticker(32)
    dark = _run_effect("pixel_outline", sticker, color_hex="auto_dark")
    light = _run_effect("pixel_outline", sticker, color_hex="auto_light")
    subject = sticker[:, :, 3] > 0.9
    mean = sticker[:, :, :3][subject].mean(axis=0)
    dark_ink = dark[:, :, :3][(dark[:, :, 3] > 0.99) & (sticker[:, :, 3] <= 0.05)]
    light_ink = light[:, :, :3][(light[:, :, 3] > 0.99) & (sticker[:, :, 3] <= 0.05)]
    if dark_ink.size:
        assert float(dark_ink.mean()) < float(mean.mean())
    if light_ink.size:
        assert float(light_ink.mean()) > float(mean.mean())


def test_pixel_outline_edges_mode_follows_a_step() -> None:
    """In edges mode the rim lands on the strong luminance edge, and nowhere else."""
    img = np.full((32, 32, 3), 0.05, dtype=np.float32)
    img[:, 16:] = 0.95
    out = _run_effect("pixel_outline", img, mode="edges", threshold=0.3, thickness=1)
    changed = np.abs(out - img).max(axis=2) > 1e-6
    assert bool(changed.any())
    assert not bool(changed[:, :8].any()) and not bool(changed[:, 24:].any())
    assert bool(changed[:, 14:19].any())


def test_pixel_outline_helper_dilates_only_through_the_axes() -> None:
    """The dilation helper grows a cross, not a square corner."""
    mask = np.zeros((7, 7), dtype=bool)
    mask[3, 3] = True
    grown = _dilate(mask, 1)
    assert int(grown.sum()) == 5
    assert not bool(grown[2, 2])
    assert bool(grown[2, 3]) and bool(grown[3, 2])


def test_the_edge_magnitude_helper_is_flat_on_a_flat_frame() -> None:
    """A constant frame has no edge, and a step has one exactly at the boundary."""
    flat = np.full((8, 8, 3), 0.5, dtype=np.float32)
    assert float(_edge_magnitude(flat).max()) == 0.0
    step = np.zeros((8, 8, 3), dtype=np.float32)
    step[:, 4:] = 1.0
    edges = _edge_magnitude(step)
    assert float(edges[:, 0].max()) == 0.0
    assert float(edges.max()) > 0.2


# --------------------------------------------------------------------------------------
# Oklab gradient maps in recolor
# --------------------------------------------------------------------------------------


def test_the_library_holds_the_twenty_four_curated_maps() -> None:
    """Every name of the card is there, with at least three well formed stops."""
    assert tuple(sorted(GRADIENT_MAPS)) == tuple(sorted(CARD_GRADIENT_MAPS))
    assert len(GRADIENT_MAPS) == 24
    for name, stops in GRADIENT_MAPS.items():
        assert len(stops) >= 3, name
        for code in stops:
            assert len(code) == 7 and code.startswith("#"), (name, code)
            int(code[1:], 16)  # raises on a malformed hex digit


def test_recolor_exposes_gradient_map_as_a_source() -> None:
    """The source choice carries gradient_map, and the map parameter is only active there."""
    specs = {spec.id: spec for spec in get_effect("recolor").params}
    assert "gradient_map" in specs["source"].choices
    assert specs["gradient_map"].choices == tuple(GRADIENT_MAPS)
    defaults = resolve_params(tuple(specs.values()), {})
    gradient = resolve_params(tuple(specs.values()), {"source": "gradient_map"})
    assert param_active(specs["gradient_map"], gradient)
    assert not param_active(specs["gradient_map"], defaults)
    assert not param_active(specs["palette"], gradient)
    assert not param_active(specs["gradient_map"], {"source": "palette"})


@pytest.mark.parametrize("name", CARD_GRADIENT_MAPS)
def test_every_gradient_map_renders_a_bounded_frame(name: str) -> None:
    """Each map remaps a luminance ramp into finite float32 inside [0, 1]."""
    ramp = np.repeat(np.linspace(0.0, 1.0, 64, dtype=np.float32).reshape(1, 64, 1), 3, axis=2)
    out = _run_effect("recolor", ramp, source="gradient_map", gradient_map=name)
    assert out.shape == ramp.shape
    assert out.dtype == np.float32
    assert np.all(np.isfinite(out))
    assert float(out.min()) >= 0.0 and float(out.max()) <= 1.0
    assert not np.array_equal(out, ramp)


def test_gradient_map_endpoints_are_the_authored_stops() -> None:
    """Pure black lands on the first stop, pure white on the last, stop for stop."""
    black = np.zeros((2, 2, 3), dtype=np.float32)
    white = np.ones((2, 2, 3), dtype=np.float32)
    for name in ("thermal", "cyanotype", "synthwave", "copper_oxide"):
        stops = _hex_ramp(name)
        low = _run_effect("recolor", black, source="gradient_map", gradient_map=name)
        high = _run_effect("recolor", white, source="gradient_map", gradient_map=name)
        assert np.allclose(low[0, 0], stops[0], atol=1e-5), name
        assert np.allclose(high[0, 0], stops[-1], atol=1e-5), name


def test_gradient_map_invert_flips_the_ramp() -> None:
    """Inverting swaps the two ends of the map, like it does for the other sources."""
    black = np.zeros((2, 2, 3), dtype=np.float32)
    normal = _run_effect("recolor", black, source="gradient_map", gradient_map="thermal")
    inverted = _run_effect(
        "recolor", black, source="gradient_map", gradient_map="thermal", invert=True
    )
    assert not np.allclose(normal, inverted)
    assert np.allclose(inverted[0, 0], _hex_ramp("thermal")[-1], atol=1e-5)


def test_gradient_map_discrete_mode_uses_only_the_stops() -> None:
    """Discrete mode quantises onto the stop colours, not onto the interpolated ramp."""
    ramp = np.repeat(np.linspace(0.0, 1.0, 64, dtype=np.float32).reshape(1, 64, 1), 3, axis=2)
    stops = _hex_ramp("thermal")
    out = _run_effect(
        "recolor", ramp, source="gradient_map", gradient_map="thermal", mode="discrete"
    )
    unique = np.unique(out.reshape(-1, 3), axis=0)
    assert unique.shape[0] == stops.shape[0]
    for colour in unique:
        assert float(np.linalg.norm(stops - colour[None, :], axis=1).min()) < 1e-5


def test_gradient_map_strength_zero_is_the_identity() -> None:
    """strength=0 never touches the frame, whatever the source."""
    img = _photo(16, 24)
    out = _run_effect("recolor", img, source="gradient_map", strength=0.0)
    assert np.array_equal(out, img)


def test_gradient_map_keeps_the_alpha_plane_and_the_void_clean() -> None:
    """On RGBA the coverage is handed back untouched and nothing is painted under the void."""
    sticker = _sticker(32)
    out = recolor(
        sticker,
        resolve_params(
            get_effect("recolor").params, {"source": "gradient_map", "gradient_map": "blueprint"}
        ),
        np.random.default_rng(0),
    )
    assert np.array_equal(out[:, :, 3], sticker[:, :, 3])
    hidden = out[:, :, 3] <= 1e-4
    assert np.all(out[:, :, :3][hidden] == 0.0)


def test_an_unknown_gradient_map_is_rejected() -> None:
    """A name outside the library raises instead of rendering a silent grey."""
    img = _photo(8, 8)
    with pytest.raises(ValueError, match="unknown recolor gradient map"):
        recolor(
            img,
            {"source": "gradient_map", "gradient_map": "no_such_map"},
            np.random.default_rng(0),
        )


def test_oklab_round_trip_recovers_the_srgb_colour() -> None:
    """The inverse Oklab transform is exact enough not to shift any authored stop."""
    stops = _hex_ramp("ultraviolet")
    restored = _oklab_to_srgb(color.srgb_to_oklab(stops))
    assert np.allclose(restored, stops, atol=1e-5)


def test_oklab_to_srgb_sanitises_nan_and_infinity() -> None:
    """A NaN or an infinity never reaches the frame, and never spreads to a clean pixel."""
    frame = np.zeros((2, 2, 3), dtype=np.float32)
    frame[0, 0] = [0.5, 0.0, 0.0]
    frame[1, 1] = [np.nan, np.inf, -np.inf]
    out = _oklab_to_srgb(frame)
    assert np.all(np.isfinite(out))
    assert float(out.min()) >= 0.0 and float(out.max()) <= 1.0
    reference = _oklab_to_srgb(np.array([[0.5, 0.0, 0.0]], dtype=np.float32))
    assert np.allclose(out[0, 0], reference[0])
    huge = _oklab_to_srgb(np.array([[1e30, -1e30, 1e30]], dtype=np.float32))
    assert np.all(np.isfinite(huge))


def test_oklab_interpolation_does_not_sag_into_grey() -> None:
    """Red to cyan halfway is a warm colour in Oklab, and dead grey in plain sRGB."""
    ramp = np.array([[1.0, 0.0, 0.0], [0.0, 1.0, 1.0]], dtype=np.float32)
    lum = np.full((1, 3), 0.5, dtype=np.float32)
    sRGB_mid = _remap_gradient(lum, ramp)[0, 1]
    oklab_mid = _remap_gradient_oklab(lum, ramp)[0, 1]
    assert float(sRGB_mid.max() - sRGB_mid.min()) < 1e-6
    assert float(oklab_mid.max() - oklab_mid.min()) > 0.15
    assert not np.allclose(sRGB_mid, oklab_mid)


def test_every_curated_map_rises_in_perceptual_lightness() -> None:
    """No curated map dips back down: the ramp is authored dark to light, stop for stop."""
    lum = np.linspace(0.0, 1.0, 96, dtype=np.float32).reshape(1, 96)
    for name in GRADIENT_MAPS:
        out = _remap_gradient_oklab(lum, _hex_ramp(name))
        lightness = color.srgb_to_oklab(out.astype(np.float32))[0, :, 0]
        assert float(np.diff(lightness).min()) > -1e-4, name


def test_procedural_and_editorial_modules_import_without_qt() -> None:
    """Neither new module pulls a GUI toolkit: the engine still runs headless."""
    for module in (procedural, editorial):
        source = Path(module.__file__).read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for name in names:
                assert not name.startswith("PySide6"), module.__name__
