"""Tests for the luminance-based recolor effect."""

from __future__ import annotations

import warnings

import numpy as np
import pytest

from lattice.effects.recolor import _linear_luminance, recolor
from lattice.palettes.builtin import builtin_names
from lattice.palettes.library import get_library, library_names
from lattice.registry import get_effect, resolve_params

EFFECT_ID = "recolor"
SHAPES = ((1, 1), (1, 5), (5, 1), (37, 23), (64, 64))


def _apply(img: np.ndarray, seed: int = 0, **params: object) -> np.ndarray:
    """Run recolor through resolve_params with the given overrides."""
    info = get_effect(EFFECT_ID)
    resolved = resolve_params(info.params, params)
    return info.fn(img, resolved, np.random.default_rng(seed))


def _flat(rgb: tuple[float, float, float], shape: tuple[int, int] = (16, 16)) -> np.ndarray:
    """Return a solid colour float32 image."""
    img = np.empty((*shape, 3), dtype=np.float32)
    img[:, :, 0] = rgb[0]
    img[:, :, 1] = rgb[1]
    img[:, :, 2] = rgb[2]
    return img


def _hex_to_rgb(code: str) -> np.ndarray:
    """Convert #RRGGBB to a float32 RGB triple."""
    digits = code.lstrip("#")
    return np.array([int(digits[i : i + 2], 16) / 255.0 for i in (0, 2, 4)], dtype=np.float32)


def test_registration_and_defaults() -> None:
    """The effect is registered with bounded specs and expected defaults."""
    info = get_effect(EFFECT_ID)
    assert info.name == "Recolor"
    assert [spec.id for spec in info.params] == [
        "source",
        "palette",
        "gradient_map",
        "stops",
        "color_1",
        "color_2",
        "color_3",
        "color_4",
        "mode",
        "invert",
        "strength",
    ]
    defaults = resolve_params(info.params, {})
    assert defaults == {
        "source": "custom",
        "palette": "gameboy",
        "gradient_map": "cyanotype",
        "stops": 2,
        "color_1": "#140C1C",
        "color_2": "#D04648",
        "color_3": "#DAD45E",
        "color_4": "#DEEED6",
        "mode": "gradient",
        "invert": False,
        "strength": 1.0,
    }
    palette_spec = next(spec for spec in info.params if spec.id == "palette")
    expected_palettes = tuple(sorted(set(builtin_names()) | set(library_names())))
    assert palette_spec.choices == expected_palettes


@pytest.mark.parametrize("shape", SHAPES)
def test_shape_dtype_contiguity_and_range(shape: tuple[int, int]) -> None:
    """Any image shape yields a contiguous float32 image in [0, 1] of the same shape."""
    img = np.random.default_rng(42).random((*shape, 3), dtype=np.float32)
    out = _apply(img)
    assert out.shape == img.shape
    assert out.dtype == np.float32
    assert out.flags["C_CONTIGUOUS"]
    assert float(out.min()) >= 0.0
    assert float(out.max()) <= 1.0


def test_deterministic_and_does_not_mutate_input(photo_like: np.ndarray) -> None:
    """Repeated calls give identical bytes and leave the input untouched."""
    original = photo_like.copy()
    first = _apply(photo_like, seed=0, stops=3)
    second = _apply(photo_like, seed=99, stops=3)
    assert first.tobytes() == second.tobytes()
    assert np.array_equal(photo_like, original)


@pytest.mark.parametrize("stops", (2, 3, 4))
def test_custom_stops_map_black_to_first_and_white_to_last(stops: int) -> None:
    """Pure black maps to color_1 and pure white maps to color_{stops}."""
    colors = ("#000000", "#FF004D", "#29ADFF", "#FFFFFF")
    black_out = _apply(
        _flat((0.0, 0.0, 0.0)),
        source="custom",
        stops=stops,
        color_1=colors[0],
        color_2=colors[1],
        color_3=colors[2],
        color_4=colors[3],
        mode="gradient",
    )
    white_out = _apply(
        _flat((1.0, 1.0, 1.0)),
        source="custom",
        stops=stops,
        color_1=colors[0],
        color_2=colors[1],
        color_3=colors[2],
        color_4=colors[3],
        mode="gradient",
    )
    assert np.allclose(black_out[0, 0], _hex_to_rgb(colors[0]), atol=1e-6)
    assert np.allclose(white_out[0, 0], _hex_to_rgb(colors[stops - 1]), atol=1e-6)


def test_custom_stops_count_changes_output(gradient: np.ndarray) -> None:
    """Using 2, 3 or 4 stops yields distinct colour ramps on a full grey ramp."""
    out_2 = _apply(gradient, source="custom", stops=2)
    out_3 = _apply(gradient, source="custom", stops=3)
    out_4 = _apply(gradient, source="custom", stops=4)
    assert not np.array_equal(out_2, out_3)
    assert not np.array_equal(out_3, out_4)
    assert not np.array_equal(out_2, out_4)


def test_palette_mode_supports_builtin_and_library_sorted_by_luminance() -> None:
    """Palette mode accepts built-in and library palettes sorted dark to light."""
    black = _flat((0.0, 0.0, 0.0))
    white = _flat((1.0, 1.0, 1.0))

    # cmyk_5 is deliberately unsorted in BUILTIN (starts with white, ends with black).
    # Hard-coded expected order by Rec.709 luminance: black, magenta, cyan, yellow, white.
    assert np.allclose(
        _apply(black, source="palette", palette="cmyk_5")[0, 0], [0.0, 0.0, 0.0], atol=1e-6
    )
    assert np.allclose(
        _apply(white, source="palette", palette="cmyk_5")[0, 0], [1.0, 1.0, 1.0], atol=1e-6
    )
    band_levels = (0.1, 0.3, 0.5, 0.7, 0.9)
    expected_cmyk_order = (
        [0.0, 0.0, 0.0],
        [1.0, 0.0, 1.0],
        [0.0, 1.0, 1.0],
        [1.0, 1.0, 0.0],
        [1.0, 1.0, 1.0],
    )
    for level, expected_rgb in zip(band_levels, expected_cmyk_order, strict=True):
        out = _apply(
            _flat((level, level, level), (2, 2)),
            source="palette",
            palette="cmyk_5",
            mode="discrete",
        )
        assert np.allclose(out[0, 0], expected_rgb, atol=1e-6)

    # Library palette (nord) works the same way.
    lib_pal = get_library("nord")
    lib_order = np.argsort(_linear_luminance(lib_pal), kind="mergesort")
    sorted_nord = lib_pal[lib_order]
    assert np.allclose(
        _apply(black, source="palette", palette="nord")[0, 0], sorted_nord[0], atol=1e-6
    )
    assert np.allclose(
        _apply(white, source="palette", palette="nord")[0, 0], sorted_nord[-1], atol=1e-6
    )


def test_gradient_vs_discrete_mode(gradient: np.ndarray) -> None:
    """Discrete mode emits only exact ramp colours, whereas gradient interpolates."""
    grad = _apply(gradient, source="custom", stops=3, mode="gradient")
    disc = _apply(gradient, source="custom", stops=3, mode="discrete")
    assert not np.array_equal(grad, disc)

    unique_grad = np.unique(grad.reshape(-1, 3), axis=0)
    unique_disc = np.unique(disc.reshape(-1, 3), axis=0)
    assert unique_grad.shape[0] > 3
    assert unique_disc.shape[0] <= 3

    expected = np.stack(
        [_hex_to_rgb("#140C1C"), _hex_to_rgb("#D04648"), _hex_to_rgb("#DAD45E")], axis=0
    )
    for colour in unique_disc:
        distances = np.linalg.norm(expected - colour[None, :], axis=1)
        assert float(distances.min()) < 1e-6


def test_invert_flips_the_ramp_endpoints() -> None:
    """Inverting swaps shadow and highlight colours for both custom and palette modes."""
    black = _flat((0.0, 0.0, 0.0))
    white = _flat((1.0, 1.0, 1.0))

    normal_black = _apply(black, source="custom", stops=2, invert=False)
    normal_white = _apply(white, source="custom", stops=2, invert=False)
    inv_black = _apply(black, source="custom", stops=2, invert=True)
    inv_white = _apply(white, source="custom", stops=2, invert=True)
    assert np.allclose(inv_black, normal_white, atol=1e-6)
    assert np.allclose(inv_white, normal_black, atol=1e-6)

    pal_normal_black = _apply(black, source="palette", palette="gameboy", invert=False)
    pal_normal_white = _apply(white, source="palette", palette="gameboy", invert=False)
    pal_inv_black = _apply(black, source="palette", palette="gameboy", invert=True)
    pal_inv_white = _apply(white, source="palette", palette="gameboy", invert=True)
    assert np.allclose(pal_inv_black, pal_normal_white, atol=1e-6)
    assert np.allclose(pal_inv_white, pal_normal_black, atol=1e-6)


def test_strength_blends_input_and_recolored(photo_like: np.ndarray) -> None:
    """strength=0 is identity, strength=1 is full recolor, strength=0.5 is the midpoint."""
    zero = _apply(photo_like, strength=0.0)
    half = _apply(photo_like, strength=0.5)
    full = _apply(photo_like, strength=1.0)
    assert np.array_equal(zero, photo_like)
    assert np.allclose(half, 0.5 * photo_like + 0.5 * full, atol=1e-5)


def test_direct_call_accepts_arbitrary_hex_and_rejects_invalid_inputs() -> None:
    """Direct calls accept any valid #RRGGBB string and raise ValueError on bad hex or params."""
    black = _flat((0.0, 0.0, 0.0), (4, 4))
    white = _flat((1.0, 1.0, 1.0), (4, 4))
    rng = np.random.default_rng(0)

    params = {
        "source": "custom",
        "stops": 2,
        "color_1": "#123456",
        "color_2": "abcdef",
        "mode": "gradient",
        "invert": False,
        "strength": 1.0,
    }
    assert np.allclose(recolor(black, params, rng)[0, 0], _hex_to_rgb("#123456"), atol=1e-6)
    assert np.allclose(recolor(white, params, rng)[0, 0], _hex_to_rgb("#ABCDEF"), atol=1e-6)

    with pytest.raises(ValueError, match="invalid hex colour"):
        recolor(black, {**params, "color_1": "#GGGGGG"}, rng)

    with pytest.raises(ValueError, match="invalid hex colour"):
        recolor(black, {**params, "color_2": "#123"}, rng)

    with pytest.raises(ValueError, match="unknown recolor palette"):
        recolor(black, {"source": "palette", "palette": "no_such_palette"}, rng)

    with pytest.raises(ValueError, match="unknown recolor source"):
        recolor(black, {"source": "invalid"}, rng)

    with pytest.raises(ValueError, match="unknown recolor mode"):
        recolor(black, {"source": "custom", "mode": "invalid"}, rng)


def test_perceptual_luminance_preserves_midtones() -> None:
    """Mid-grey 0.5 maps near 0.5 on a black-to-white ramp, and discrete splits around 0.5."""
    mid = _flat((0.5, 0.5, 0.5), (4, 4))
    grad = _apply(
        mid,
        source="custom",
        stops=2,
        color_1="#000000",
        color_2="#FFFFFF",
        mode="gradient",
    )
    assert np.allclose(grad, 0.5, atol=1e-3)

    dark_mid = _apply(
        _flat((0.45, 0.45, 0.45), (4, 4)),
        source="custom",
        stops=2,
        color_1="#000000",
        color_2="#FFFFFF",
        mode="discrete",
    )
    bright_mid = _apply(
        _flat((0.55, 0.55, 0.55), (4, 4)),
        source="custom",
        stops=2,
        color_1="#000000",
        color_2="#FFFFFF",
        mode="discrete",
    )
    assert np.allclose(dark_mid, 0.0, atol=1e-6)
    assert np.allclose(bright_mid, 1.0, atol=1e-6)


@pytest.mark.parametrize("mode", ("gradient", "discrete"))
def test_non_finite_pixels_and_strength_produce_finite_output_without_warnings(mode: str) -> None:
    """NaN and +/-inf pixels or strength never emit RuntimeWarning or non-finite pixels."""
    dirty = np.array(
        [
            [[np.nan, 0.5, np.inf], [-np.inf, np.nan, 0.25]],
            [[0.0, 1.0, np.inf], [-np.inf, 0.5, np.nan]],
        ],
        dtype=np.float32,
    )
    rng = np.random.default_rng(0)
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        out = _apply(dirty, mode=mode)
        assert np.all(np.isfinite(out))
        assert float(out.min()) >= 0.0
        assert float(out.max()) <= 1.0

        for bad_strength in (float("nan"), float("inf"), float("-inf")):
            out_s = recolor(
                dirty,
                {"source": "custom", "stops": 2, "mode": mode, "strength": bad_strength},
                rng,
            )
            assert np.all(np.isfinite(out_s))
            assert float(out_s.min()) >= 0.0
            assert float(out_s.max()) <= 1.0


def test_resolve_params_rejects_color_outside_choice_menu() -> None:
    """resolve_params rejects a hex colour absent from the ParamSpec choice menu."""
    info = get_effect(EFFECT_ID)
    with pytest.raises(ValueError, match="invalid choice for 'color_1'"):
        resolve_params(info.params, {"color_1": "#123456"})
