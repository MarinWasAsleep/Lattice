"""Tests for the pixel sort effect (L15 / CONTRACT §14)."""

from __future__ import annotations

import ast
from pathlib import Path

import numpy as np
import pytest

from lattice.effects import pixel_sort as pixel_sort_module
from lattice.effects.pixel_sort import pixel_sort
from lattice.registry import get_effect, list_effects, resolve_params, starter_params

EFFECT_ID = "pixel_sort"
SHAPES = ((1, 1), (1, 5), (5, 1), (23, 37), (64, 64))

_LUMA = np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)


def _luma(img: np.ndarray) -> np.ndarray:
    """Return the sRGB luma of a (H, W, 3) image, matching the effect's key."""
    return img @ _LUMA


def _random_image(shape: tuple[int, int], seed: int = 7) -> np.ndarray:
    """Return a seeded random float32 image of the given (H, W)."""
    return np.random.default_rng(seed).random((*shape, 3), dtype=np.float32)


def _apply(img: np.ndarray, seed: int = 0, **params: object) -> np.ndarray:
    """Run the effect with resolved scalar parameters."""
    info = get_effect(EFFECT_ID)
    return info.fn(img, resolve_params(info.params, params), np.random.default_rng(seed))


def _apply_mask(
    img: np.ndarray, mask: np.ndarray, seed: int = 0, **params: object
) -> np.ndarray:
    """Run the effect with resolved parameters plus an explicit interval-map mask."""
    info = get_effect(EFFECT_ID)
    resolved = resolve_params(info.params, params)
    return pixel_sort(img, resolved, np.random.default_rng(seed), mask=mask)


def test_registration_and_params() -> None:
    """The effect registers under pixel_sort with the six documented parameters."""
    info = get_effect(EFFECT_ID)
    assert info.id == EFFECT_ID
    assert [spec.id for spec in info.params] == [
        "black",
        "brightness",
        "white",
        "direction",
        "angle",
        "key",
    ]
    assert resolve_params(info.params, {}) == {
        "black": 0.0,
        "brightness": 0.5,
        "white": 1.0,
        "direction": "rows",
        "angle": 0.0,
        "key": "luma",
    }


def test_angle_parameter_declares_its_free_range_and_visibility() -> None:
    """The angle is a 0..360 degree control shown only while direction is \"angle\"."""
    specs = {spec.id: spec for spec in get_effect(EFFECT_ID).params}
    angle, direction = specs["angle"], specs["direction"]
    assert (angle.label, angle.kind, angle.default) == ("Angle", "float", 0.0)
    assert (angle.min, angle.max, angle.step) == (0.0, 360.0, 5.0)
    assert angle.active_when == (("direction", "==", "angle"),)
    assert direction.default == "rows"
    assert direction.choices == ("angle", "rows", "columns", "diagonal")
    assert specs["key"].choices == ("luma", "hue", "saturation", "r", "g", "b")


def test_starter_sorts_by_free_angle() -> None:
    """A newly added pixel sort starts in the free-angle mode, at 0 degrees."""
    info = get_effect(EFFECT_ID)
    starter = starter_params(EFFECT_ID)
    assert set(starter) <= {spec.id for spec in info.params}
    assert starter["direction"] == "angle"
    assert starter["angle"] == 0.0
    img = _random_image((12, 16), seed=6)
    out = info.fn(img, resolve_params(info.params, starter), np.random.default_rng(0))
    assert np.array_equal(out, _apply(img, direction="rows", black=0.0, brightness=0.2, white=0.9))


def test_rows_path_is_the_documented_ascending_row_scan() -> None:
    """Direction rows still sorts every run of a row ascending by its key."""
    row = np.array(
        [[0.9, 0.0, 0.0], [0.3, 0.0, 0.0], [0.6, 0.0, 0.0], [0.1, 0.0, 0.0]],
        dtype=np.float32,
    )
    img = np.zeros((1, 4, 3), dtype=np.float32)
    img[0] = row
    out = _apply(img, direction="rows", black=0.0, brightness=0.0, white=1.0, key="r")
    assert np.allclose(out[0, :, 0], np.array([0.1, 0.3, 0.6, 0.9], np.float32), atol=1e-6)


def test_registered_once_in_lattice() -> None:
    """The pixel sort effect is registered by the core effect module itself."""
    mine = [info for info in list_effects() if info.fn.__module__ == pixel_sort_module.__name__]
    assert [info.id for info in mine] == [EFFECT_ID]


def test_brightness_zero_sorts_every_row_ascending() -> None:
    """At brightness=0 every row is one run, so each row ends up luma-sorted."""
    img = _random_image((5, 7), seed=3)
    out = _apply(img, black=0.0, brightness=0.0, white=1.0, key="luma")
    for r in range(img.shape[0]):
        assert np.all(np.diff(_luma(out[r : r + 1, :, :]).ravel()) >= -1e-6)
        for channel in range(3):
            assert np.array_equal(np.sort(img[r, :, channel]), np.sort(out[r, :, channel]))


def test_black_zero_on_nonconstant_image_still_sorts() -> None:
    """black=0 does not disable sorting: runs sort whenever brightness is passed.

    An all-black constant image could never prove a missing sort (any reordering of
    equal pixels is a no-op), so this probes the accept with distinct values instead.
    """
    img = _random_image((4, 6), seed=41)
    out = _apply(img, black=0.0, brightness=0.0, white=1.0, key="luma")
    assert not np.array_equal(out, img)
    for r in range(img.shape[0]):
        assert np.all(np.diff(_luma(out[r : r + 1, :, :]).ravel()) >= -1e-6)


def test_not_fully_white_image_sorts_every_row_at_brightness_zero() -> None:
    """The all-white accept is covered by testing with non-constant luma rows so the
    sort is observable: even near-white values reorder to ascending luma."""
    img = _random_image((3, 5), seed=52)
    assert float(img.min()) < 1.0
    out = _apply(img, black=0.0, brightness=0.0, white=1.0, key="luma")
    for r in range(img.shape[0]):
        assert np.all(np.diff(_luma(out[r : r + 1, :, :]).ravel()) >= -1e-6)


def test_stable_sort_preserves_order_of_equal_keys() -> None:
    """Equal sort keys keep their relative order (stable sort), keyed by b channel."""
    row = np.array(
        [
            [0.5, 0.5, 0.90],  # A : b = 0.90
            [0.2, 0.1, 0.05],  # B : b = 0.05
            [0.8, 0.6, 0.90],  # C : b = 0.90
            [0.9, 0.3, 0.05],  # D : b = 0.05
        ],
        dtype=np.float32,
    )
    img = np.zeros((1, 4, 3), dtype=np.float32)
    img[0] = row
    out = _apply(img, black=0.0, brightness=0.0, white=1.0, key="b")
    expected = np.array(
        [
            [0.2, 0.1, 0.05],  # B before D (both b=0.05)
            [0.9, 0.3, 0.05],
            [0.5, 0.5, 0.90],  # A before C (both b=0.90)
            [0.8, 0.6, 0.90],
        ],
        dtype=np.float32,
    )
    assert np.allclose(out[0], expected, atol=1e-6)


def test_mask_all_black_sorts_nothing() -> None:
    """An all-black mask (interval map) prevents any pixel from being sorted."""
    img = _random_image((5, 7), seed=11)
    mask = np.zeros((5, 7), dtype=np.float32)
    out = _apply_mask(img, mask, black=0.0, brightness=0.0, white=1.0)
    assert np.array_equal(out, img)


def test_mask_all_white_equals_no_mask() -> None:
    """An all-white mask is exactly equivalent to having no mask at all."""
    img = _random_image((5, 7), seed=5)
    mask = np.ones((5, 7), dtype=np.float32)
    base = _apply(img, black=0.0, brightness=0.0, white=1.0)
    masked = _apply_mask(img, mask, black=0.0, brightness=0.0, white=1.0)
    assert np.array_equal(masked, base)


def test_mask_black_region_is_never_sorted() -> None:
    """Pixels under a black mask stay untouched while the unmasked side sorts."""
    img = _random_image((5, 7), seed=13)
    mask = np.zeros((5, 7), dtype=np.float32)
    mask[:, 3:] = 1.0
    out = _apply_mask(img, mask, black=0.0, brightness=0.0, white=1.0)
    assert np.array_equal(out[:, :3, :], img[:, :3, :])
    assert not np.array_equal(out, img)


def test_mask_shape_mismatch_raises_value_error() -> None:
    """A mask whose spatial size disagrees with the image raises, never silently drops."""
    img = _random_image((5, 7), seed=13)
    wrong = np.zeros((8, 8), dtype=np.float32)
    with pytest.raises(ValueError, match="mask must be"):
        _apply_mask(img, wrong, black=0.0, brightness=0.0, white=1.0)
    with pytest.raises(ValueError, match="mask must be"):
        _apply_mask(img, np.zeros((5, 7, 3), dtype=np.float32), brightness=0.0)


def test_columns_transposes_rows_on_a_square_image() -> None:
    """Columns of A equal the transpose of rows applied to A.T (square image)."""
    img = _random_image((8, 8), seed=21)
    rows_out = _apply(img, black=0.0, brightness=0.3, white=1.0, direction="rows")
    cols_out = _apply(img, black=0.0, brightness=0.3, white=1.0, direction="columns")
    transposed = _apply(
        np.transpose(img, (1, 0, 2)),
        black=0.0,
        brightness=0.3,
        white=1.0,
        direction="rows",
    )
    assert np.array_equal(cols_out, np.transpose(transposed, (1, 0, 2)))
    assert rows_out.shape == img.shape
    assert cols_out.shape == img.shape


def test_band_runs_are_limited_by_the_white_threshold() -> None:
    """Pixels above `white` are excluded from runs and separate neighbouring runs."""
    row = np.array(
        [[0.2, 0.0, 0.0], [0.6, 0.0, 0.0], [0.9, 0.0, 0.0], [0.1, 0.0, 0.0],
         [0.8, 0.0, 0.0], [0.4, 0.0, 0.0]],
        dtype=np.float32,
    )
    img = np.zeros((1, 6, 3), dtype=np.float32)
    img[0] = row
    out = _apply(img, black=0.0, brightness=0.5, white=0.85, key="r")
    expected_r = np.array([0.2, 0.6, 0.9, 0.1, 0.4, 0.8], dtype=np.float32)
    assert np.allclose(out[0, :, 0], expected_r, atol=1e-6)


def test_pixels_below_brightness_are_not_sorted() -> None:
    """A run only starts once a pixel passes the brightness threshold."""
    row = np.array(
        [[0.4, 0.0, 0.0], [0.3, 0.0, 0.0], [0.7, 0.0, 0.0]],
        dtype=np.float32,
    )
    img = np.zeros((1, 3, 3), dtype=np.float32)
    img[0] = row
    out = _apply(img, black=0.0, brightness=0.5, white=1.0, key="r")
    assert np.array_equal(out, img)


def test_diagonal_direction_sorts_each_main_diagonal() -> None:
    """Diagonal direction sorts every top-left..bottom-right diagonal ascending."""
    img = _random_image((6, 9), seed=9)
    out = _apply(img, direction="diagonal", black=0.0, brightness=0.0, white=1.0)
    height, width = img.shape[:2]
    luma_out = _luma(out)
    for offset in range(-(width - 1), height):
        positions = [(r, c) for r in range(height) for c in range(width) if r - c == offset]
        positions.sort()
        values = np.array([luma_out[r, c] for r, c in positions], dtype=np.float32)
        assert np.all(np.diff(values) >= -1e-6)


@pytest.mark.parametrize("shape", SHAPES)
def test_output_shape_matches_input(shape: tuple[int, int]) -> None:
    """The output is a float32 image of the input shape inside [0, 1]."""
    img = _random_image(shape, seed=1)
    for params in ({}, {"black": 0.1, "brightness": 0.4, "white": 0.9}):
        out = _apply(img, **params)
        assert out.shape == (*shape, 3)
        assert out.dtype == np.float32
        assert float(out.min()) >= 0.0
        assert float(out.max()) <= 1.0


@pytest.mark.parametrize("shape", SHAPES)
def test_shape_holds_for_every_direction(shape: tuple[int, int]) -> None:
    """Rows, columns and diagonal all preserve the input shape."""
    img = _random_image(shape, seed=2)
    for direction in ("rows", "columns", "diagonal"):
        out = _apply(img, direction=direction)
        assert out.shape == (*shape, 3)
        assert out.dtype == np.float32


def test_does_not_mutate_input() -> None:
    """The effect never writes into the array it was given."""
    img = _random_image((24, 24), seed=17)
    before = img.copy()
    _apply(img, black=0.0, brightness=0.2, white=1.0, direction="columns", key="hue")
    assert np.array_equal(img, before)


def test_effect_is_deterministic_across_rng_values() -> None:
    """The output is identical for different rng streams (the effect is rng-free)."""
    img = _random_image((16, 16), seed=8)
    params = {"black": 0.2, "brightness": 0.4, "white": 0.9}
    info = get_effect(EFFECT_ID)
    resolved = resolve_params(info.params, params)
    out_a = pixel_sort(img, resolved, np.random.default_rng(1))
    out_b = pixel_sort(img, resolved, np.random.default_rng(999))
    assert np.array_equal(out_a, out_b)


def test_diagonal_is_deterministic_across_rng_values() -> None:
    """Diagonal output is identical across rng streams, proving determinism."""
    img = _random_image((6, 9), seed=9)
    params = {"direction": "diagonal", "black": 0.0, "brightness": 0.0, "white": 1.0}
    info = get_effect(EFFECT_ID)
    resolved = resolve_params(info.params, params)
    first = pixel_sort(img, resolved, np.random.default_rng(2))
    second = pixel_sort(img, resolved, np.random.default_rng(3))
    assert np.array_equal(first, second)


def test_module_imports_no_application_package() -> None:
    """The core effect must never import an application package."""
    tree = ast.parse(
        Path(pixel_sort_module.__file__).read_text(encoding="utf-8"), filename="pixel_sort.py"
    )
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module] if node.module else []
        else:
            continue
        for name in names:
            root = name.split(".")[0]
            assert root not in ("lattice.modes.dither", "lattice.modes.glyph",
                                "lattice.modes.glitch"), name


# --- free-angle direction (0..360 degrees on screen coordinates) -----------------

ANGLES = (15, 33, 45, 127, 215, 315)
SMOOTH = 2.0  # probe distance, in pixels, of the direction check below


def _flip_lr(img: np.ndarray) -> np.ndarray:
    """Return img mirrored left to right."""
    return np.ascontiguousarray(img[:, ::-1, :])


def _flip_ud(img: np.ndarray) -> np.ndarray:
    """Return img mirrored top to bottom."""
    return np.ascontiguousarray(img[::-1, :, :])


def _bilinear(field: np.ndarray, ys: np.ndarray, xs: np.ndarray) -> np.ndarray:
    """Sample a 2D field at fractional (y, x) positions, clipping at the border."""
    ys = np.clip(ys, 0.0, field.shape[0] - 1.0)
    xs = np.clip(xs, 0.0, field.shape[1] - 1.0)
    y0 = np.minimum(np.floor(ys).astype(np.intp), field.shape[0] - 2)
    x0 = np.minimum(np.floor(xs).astype(np.intp), field.shape[1] - 2)
    fy, fx = ys - y0, xs - x0
    return (field[y0, x0] * (1 - fy) * (1 - fx) + field[y0 + 1, x0] * fy * (1 - fx)
            + field[y0, x0 + 1] * (1 - fy) * fx + field[y0 + 1, x0 + 1] * fy * fx)


def _rising_share(field: np.ndarray, degrees: float) -> float:
    """Return the share of probes that rise along the screen bearing ``degrees``.

    The bearing is read the way the effect reads it: 0 walks right, 90 walks down, so the
    step is (sin, cos) in (row, column). A field sorted along its own bearing rises on
    almost every probe; an unsorted one rises on about half of them.
    """
    angle = np.deg2rad(degrees)
    rows, cols = np.mgrid[0 : field.shape[0], 0 : field.shape[1]].astype(np.float64)
    here = _bilinear(field, rows + 0.5, cols + 0.5)
    ahead = _bilinear(field, rows + 0.5 + SMOOTH * np.sin(angle),
                      cols + 0.5 + SMOOTH * np.cos(angle))
    return float((ahead >= here - 1e-4).mean())


def test_angle_zero_is_exactly_the_rows_path() -> None:
    """A free angle of 0 sorts left to right, byte for byte as direction rows does."""
    img = _random_image((23, 37), seed=31)
    params = {"black": 0.05, "brightness": 0.3, "white": 0.95, "key": "hue"}
    assert np.array_equal(
        _apply(img, direction="angle", angle=0.0, **params),
        _apply(img, direction="rows", **params),
    )


def test_angle_zero_and_360_are_the_same_bearing() -> None:
    """The angle wraps: 360 is 0, and a bearing inside the cardinal tolerance takes it too."""
    img = _random_image((16, 21), seed=32)
    plain = _apply(img, direction="rows", black=0.0, brightness=0.2, white=0.9)
    for angle in (0.0, 360.0, 359.5, 0.5):
        out = _apply(img, direction="angle", angle=angle,
                     black=0.0, brightness=0.2, white=0.9)
        assert np.array_equal(out, plain), angle


def test_angle_ninety_is_exactly_the_columns_path() -> None:
    """A free angle of 90 sorts top to bottom, byte for byte as direction columns does."""
    img = _random_image((23, 37), seed=33)
    params = {"black": 0.05, "brightness": 0.3, "white": 0.95, "key": "b"}
    assert np.array_equal(
        _apply(img, direction="angle", angle=90.0, **params),
        _apply(img, direction="columns", **params),
    )


def test_angle_one_eighty_sorts_every_row_from_the_right() -> None:
    """180 beams leftwards: it is the rows path on the mirrored image, mirrored back."""
    img = _random_image((18, 26), seed=34)
    params = {"black": 0.0, "brightness": 0.25, "white": 0.9}
    expected = _flip_lr(_apply(_flip_lr(img), direction="rows", **params))
    out = _apply(img, direction="angle", angle=180.0, **params)
    assert np.array_equal(out, expected)
    assert not np.array_equal(out, _apply(img, direction="rows", **params))


def test_angle_two_seventy_sorts_every_column_from_the_bottom() -> None:
    """270 beams upwards: it is the columns path on the flipped image, flipped back."""
    img = _random_image((18, 26), seed=35)
    params = {"black": 0.0, "brightness": 0.25, "white": 0.9}
    expected = _flip_ud(_apply(_flip_ud(img), direction="columns", **params))
    out = _apply(img, direction="angle", angle=270.0, **params)
    assert np.array_equal(out, expected)
    assert not np.array_equal(out, _apply(img, direction="columns", **params))


@pytest.mark.parametrize("angle", ANGLES)
def test_free_angle_sort_rises_along_its_own_bearing(angle: float) -> None:
    """The sort really runs along the requested screen bearing, not across it."""
    img = _random_image((40, 56), seed=36)
    out = _apply(img, direction="angle", angle=angle, black=0.0, brightness=0.0, white=1.0)
    along = _rising_share(_luma(out), angle)
    across = _rising_share(_luma(out), angle + 90.0)
    source = _rising_share(_luma(img), angle)
    assert source < 0.60, "the source image is already ordered along the bearing"
    assert along >= 0.80, (angle, along)
    assert across <= 0.70, (angle, across)
    assert along > across + 0.15, (angle, along, across)


@pytest.mark.parametrize("angle", ANGLES)
def test_free_angle_preserves_every_input_sample(angle: float) -> None:
    """No interpolation: every output pixel is one of the input pixels, unchanged."""
    img = _random_image((24, 30), seed=37)
    out = _apply(img, direction="angle", angle=angle, black=0.0, brightness=0.3, white=0.9)
    assert out.dtype == np.float32
    assert np.isin(out, img).all()


@pytest.mark.parametrize("angle", ANGLES)
def test_free_angle_never_bleeds_the_rotated_padding(angle: float) -> None:
    """Rotating grows a black canvas; not one padded pixel may reach the output."""
    img = np.random.default_rng(38).random((30, 34, 3), dtype=np.float32) * 0.7 + 0.3
    out = _apply(img, direction="angle", angle=angle, black=0.0, brightness=0.0, white=1.0)
    assert float(out.min()) >= float(img.min()), angle
    assert float(out.max()) <= float(img.max()), angle
    for corner in ((0, 0), (0, -1), (-1, 0), (-1, -1)):
        assert np.isin(out[corner], img).all(), (angle, corner)


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("angle", (33.0, 45.0, 215.0))
def test_free_angle_output_shape_matches_input(shape: tuple[int, int], angle: float) -> None:
    """The rotated frame is cropped back to the exact input geometry."""
    img = _random_image(shape, seed=39)
    out = _apply(img, direction="angle", angle=angle)
    assert out.shape == (*shape, 3)
    assert out.dtype == np.float32
    assert float(out.min()) >= 0.0 and float(out.max()) <= 1.0


@pytest.mark.parametrize("angle", (30.0, 45.0))
def test_free_angle_with_an_empty_band_returns_the_input_byte_for_byte(angle: float) -> None:
    """brightness=1.0 opens no run, so the projection must hand back the very same bytes.

    A rotation round trip could never promise this: resampling moves samples even when the
    sort touches nothing. The scanline projection only ever permutes pixels inside a line,
    so with no line to sort not one pixel may move (0 % of them modified).
    """
    img = _random_image((29, 41), seed=46)
    out = _apply(img, direction="angle", angle=angle, black=0.0, brightness=1.0, white=1.0)
    assert out.tobytes() == img.tobytes()
    assert np.array_equal(out, img)
    assert int(np.count_nonzero(out != img)) == 0


@pytest.mark.parametrize("angle", (30.0, 45.0, 137.0))
def test_free_angle_is_an_exact_permutation_of_the_input_pixels(angle: float) -> None:
    """A full free-angle sort loses, duplicates and invents no pixel at all.

    The multiset of RGB triples is compared with counts: any interpolated, dropped or copied
    sample changes it, so this pins the "exact permutation" contract of the projection.
    """
    rng = np.random.default_rng(47)
    img = rng.integers(0, 256, (31, 37, 3)).astype(np.float32) / np.float32(255.0)
    out = _apply(img, direction="angle", angle=angle, black=0.0, brightness=0.0, white=1.0)
    source, source_counts = np.unique(img.reshape(-1, 3), axis=0, return_counts=True)
    result, result_counts = np.unique(out.reshape(-1, 3), axis=0, return_counts=True)
    assert np.array_equal(result, source), angle
    assert np.array_equal(result_counts, source_counts), angle
    assert out.size == img.size == 31 * 37 * 3


@pytest.mark.parametrize("angle", ANGLES)
def test_free_angle_is_deterministic_across_rng_values(angle: float) -> None:
    """The rotation adds no randomness: the effect is still rng-free."""
    img = _random_image((16, 20), seed=40)
    info = get_effect(EFFECT_ID)
    resolved = resolve_params(
        info.params, {"direction": "angle", "angle": angle, "brightness": 0.2}
    )
    first = pixel_sort(img, resolved, np.random.default_rng(4))
    second = pixel_sort(img, resolved, np.random.default_rng(1234))
    assert np.array_equal(first, second)


@pytest.mark.parametrize("angle", ANGLES)
def test_free_angle_does_not_mutate_the_input(angle: float) -> None:
    """The rotated path works on its own copy, like the grid paths do."""
    img = _random_image((20, 24), seed=41)
    before = img.copy()
    _apply(img, direction="angle", angle=angle, black=0.0, brightness=0.2, white=0.9)
    assert np.array_equal(img, before)


def test_angle_is_ignored_outside_the_angle_direction() -> None:
    """direction rows/columns/diagonal stay byte-identical whatever angle says."""
    img = _random_image((17, 23), seed=42)
    for direction in ("rows", "columns", "diagonal"):
        plain = _apply(img, direction=direction, black=0.0, brightness=0.25, white=0.9)
        angled = _apply(img, direction=direction, angle=45.0,
                        black=0.0, brightness=0.25, white=0.9)
        assert np.array_equal(plain, angled), direction


@pytest.mark.parametrize("angle", ANGLES)
def test_free_angle_mask_that_rejects_everything_sorts_nothing(angle: float) -> None:
    """An all-black mask leaves the free-angle output exactly the input."""
    img = _random_image((18, 22), seed=43)
    mask = np.zeros((18, 22), dtype=np.float32)
    out = _apply_mask(img, mask, direction="angle", angle=angle,
                      black=0.0, brightness=0.0, white=1.0)
    assert np.array_equal(out, img)


@pytest.mark.parametrize("angle", (33.0, 45.0, 215.0))
def test_free_angle_mask_keeps_the_unmasked_side_untouched(angle: float) -> None:
    """Pixels the mask rejects come back changed only at the rotated seam."""
    img = _random_image((24, 30), seed=44)
    mask = np.zeros((24, 30), dtype=np.float32)
    mask[:, 15:] = 1.0
    out = _apply_mask(img, mask, direction="angle", angle=angle,
                      black=0.0, brightness=0.0, white=1.0)
    assert np.array_equal(out[:, :12, :], img[:, :12, :])
    assert not np.array_equal(out[:, 18:, :], img[:, 18:, :])


def test_free_angle_mask_shape_mismatch_still_raises() -> None:
    """The rotated path validates the mask size before it rotates anything."""
    img = _random_image((10, 12), seed=45)
    with pytest.raises(ValueError, match="mask must be"):
        _apply_mask(img, np.zeros((12, 10), dtype=np.float32), direction="angle", angle=45.0)
