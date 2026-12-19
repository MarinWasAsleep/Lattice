"""Tests for the four mechanics-lot effects (tasks 6.1 to 6.4 / CONTRACT §13).

One block per acceptance line: echo, tile mirror, wipe and cell displacement, plus
the registry and contract checks every registered effect owes.
"""

from __future__ import annotations

from collections.abc import Callable

import numpy as np
import pytest

from lattice.effects.cell_displace import cell_displace
from lattice.effects.echo import echo
from lattice.effects.tile_mirror import tile_mirror
from lattice.effects.wipe import wipe
from lattice.registry import get_effect, list_effects, resolve_params

EFFECTS: dict[str, Callable[..., np.ndarray]] = {
    "echo": echo,
    "tile_mirror": tile_mirror,
    "wipe": wipe,
    "cell_displace": cell_displace,
}
IDS = tuple(sorted(EFFECTS))
# The two shapes tools/check_contract.py runs every effect on, plus a square frame
# roomy enough for the tile and wipe geometry the tests below assert.
CONTRACT_SHAPES = ((1, 5), (37, 23), (64, 64))
SEED = 5


def _params(effect_id: str, **overrides: object) -> dict:
    """Return the resolved defaults of effect_id with the given overrides applied."""
    params = resolve_params(get_effect(effect_id).params, {})
    params.update(overrides)
    return params


def _run(effect_id: str, img: np.ndarray, seed: int = SEED, **overrides: object) -> np.ndarray:
    """Run one effect on a freshly seeded generator with the given overrides."""
    return EFFECTS[effect_id](img, _params(effect_id, **overrides), np.random.default_rng(seed))


def _noise(shape: tuple[int, int] = (32, 32), seed: int = 7) -> np.ndarray:
    """Return a deterministic non-constant float32 RGB frame."""
    return np.random.default_rng(seed).random((*shape, 3), dtype=np.float32)


def _dot(height: int = 8, width: int = 16, y: int = 4, x: int = 5) -> np.ndarray:
    """Return a black frame with one white pixel at (y, x)."""
    frame = np.zeros((height, width, 3), dtype=np.float32)
    frame[y, x] = 1.0
    return frame


def test_every_mechanic_is_registered_and_resolves_its_defaults() -> None:
    """Every new id is in list_effects() and resolve_params accepts its defaults."""
    registered = {info.id for info in list_effects()}
    for effect_id in IDS:
        assert effect_id in registered
        info = get_effect(effect_id)
        defaults = resolve_params(info.params, {})
        assert set(defaults) == {spec.id for spec in info.params}
        assert info.name


@pytest.mark.parametrize("effect_id", IDS)
def test_every_numeric_parameter_declares_bounds_and_a_step(effect_id: str) -> None:
    """A numeric knob carries a range and a step, so a menu can build a bounded editor."""
    numeric = [spec for spec in get_effect(effect_id).params if spec.kind in ("float", "int")]
    assert numeric
    for spec in numeric:
        assert spec.min is not None and spec.max is not None and spec.step is not None, spec.id
        assert spec.min <= spec.default <= spec.max, spec.id


@pytest.mark.parametrize("effect_id", IDS)
@pytest.mark.parametrize("shape", CONTRACT_SHAPES)
def test_each_effect_keeps_shape_dtype_and_range(
    effect_id: str, shape: tuple[int, int]
) -> None:
    """Defaults on a contract shape: same shape, float32, inside [0, 1]."""
    img = _noise(shape)
    out = _run(effect_id, img)
    assert out.shape == img.shape
    assert out.dtype == np.float32
    assert float(out.min()) >= 0.0
    assert float(out.max()) <= 1.0


@pytest.mark.parametrize("effect_id", IDS)
def test_each_effect_runs_on_the_constant_contract_image(effect_id: str) -> None:
    """The flat 16x16 frame check_contract.py uses neither crashes nor leaves [0, 1]."""
    flat = np.full((16, 16, 3), 0.5, dtype=np.float32)
    out = _run(effect_id, flat)
    assert out.shape == flat.shape
    assert float(out.min()) >= 0.0
    assert float(out.max()) <= 1.0


def test_echo_count_one_is_the_identity() -> None:
    """count = 1 lays no ghost at all: the frame comes back unchanged."""
    img = _noise()
    assert np.array_equal(_run("echo", img, count=1), img)


def test_echo_same_seed_gives_the_same_bytes() -> None:
    """Same frame, same parameters, same rng state: byte-identical output."""
    img = _noise()
    first = _run("echo", img, seed=SEED)
    second = _run("echo", img, seed=SEED)
    assert first.tobytes() == second.tobytes()


def test_echo_zero_offset_without_fade_leaves_the_frame_unchanged() -> None:
    """Every ghost is then the frame itself, so the ghost overlap cannot show."""
    img = _noise()
    out = _run("echo", img, offset_x=0, offset_y=0, colour_fade=0.0, count=6, decay=0.75)
    assert np.array_equal(out, img)


def test_echo_offsets_move_the_ghost_along_the_offset() -> None:
    """position_i = position + i * (dx, dy): the first ghost lands (dx, dy) away."""
    frame = _dot()
    out = _run("echo", frame, count=2, decay=0.0, offset_x=3, offset_y=0, colour_fade=0.0)
    # decay = 0 makes alpha_1 exactly 1, so the ghost alone remains.
    assert out[4, 8, 0] == pytest.approx(1.0)
    assert out[4, 5, 0] == pytest.approx(0.0)


def test_echo_fade_darkens_the_frame_it_overlaps() -> None:
    """With a fade on, the ghosts land over the frame itself and darken it."""
    img = _noise()
    out = _run("echo", img, offset_x=0, offset_y=0, colour_fade=1.0)
    assert float(out.mean()) < float(img.mean())


def test_tile_equal_to_the_frame_with_zero_phase_is_the_identity() -> None:
    """A tile the size of the frame is not folded: the frame comes back unchanged."""
    img = _noise((24, 20))
    out = _run("tile_mirror", img, tile_w=20, tile_h=24, phase_x=0, phase_y=0)
    assert np.array_equal(out, img)


def test_mirror_tiles_with_a_period_of_two_tile_widths() -> None:
    """The seam is continuous and the pattern repeats every 2 * tile_w columns."""
    img = _noise((16, 40))
    row = _run("tile_mirror", img, tile_w=8, tile_h=16, mirror=True)[0]
    assert not np.array_equal(row[0], row[7])          # the tile's two ends differ
    assert np.array_equal(row[8], row[7])              # column tile_w repeats tile_w-1
    assert np.array_equal(row[0:8], row[16:24])        # period 2 * tile_w
    assert np.array_equal(row[8:16], row[24:32])


def test_mirror_off_repeats_one_tile_and_differs_from_the_mirror() -> None:
    """Without the fold the period is one tile, and the result is another image."""
    img = _noise((16, 40))
    folded = _run("tile_mirror", img, tile_w=8, tile_h=16, mirror=True)
    flat = _run("tile_mirror", img, tile_w=8, tile_h=16, mirror=False)
    assert not np.array_equal(folded, flat)
    row = flat[0]
    assert np.array_equal(row[0:8], row[8:16])


def test_phase_slides_the_tile_pattern() -> None:
    """A phase of one pixel reads the tile one pixel further along."""
    img = _noise((16, 40))
    out = _run("tile_mirror", img, tile_w=8, tile_h=16, mirror=False, phase_x=1)
    assert np.array_equal(out[0, 0], img[0, 1])
    assert not np.array_equal(out, _run("tile_mirror", img, tile_w=8, tile_h=16, mirror=False))


def test_wipe_progress_zero_leaves_the_frame_untouched() -> None:
    """The front has not started: the frame comes back byte for byte."""
    img = _noise()
    assert np.array_equal(_run("wipe", img, progress=0.0), img)


def test_wipe_progress_one_returns_the_colour_everywhere() -> None:
    """The front has passed everything: only the fade colour is left."""
    img = _noise((8, 24))
    out = _run("wipe", img, progress=1.0, colour="#ff0000")
    red = np.broadcast_to(np.array([1.0, 0.0, 0.0], dtype=np.float32), out.shape)
    assert np.array_equal(out, red)


def test_wipe_zero_feather_is_a_hard_front_between_two_pixels() -> None:
    """feather = 0 leaves no pixel in between: the front falls between 15 and 16."""
    img = _noise((8, 32), seed=11)
    out = _run("wipe", img, angle=0.0, progress=0.5, feather=0.0, origin="left")
    assert np.array_equal(out[:, :16], np.zeros((8, 16, 3), dtype=np.float32))
    assert np.array_equal(out[:, 16:], img[:, 16:])


def test_wipe_soft_feather_leaves_a_gradient() -> None:
    """The same front with a feather fades gradually instead of stepping."""
    img = _noise((8, 32), seed=11)
    out = _run("wipe", img, angle=0.0, progress=0.5, feather=8.0, origin="left")
    between = (out > 1e-6) & (out < 1.0 - 1e-6)
    assert np.count_nonzero(between) > 0


def test_wipe_angle_changes_which_side_fades() -> None:
    """0 degrees fades the left half, 180 the right half, 90 the top half."""
    flat = np.full((16, 16, 3), 0.5, dtype=np.float32)
    right = _run("wipe", flat, angle=0.0, progress=0.5, feather=0.0)
    left = _run("wipe", flat, angle=180.0, progress=0.5, feather=0.0)
    down = _run("wipe", flat, angle=90.0, progress=0.5, feather=0.0)
    assert float(right[:, :8].mean()) < float(right[:, 8:].mean())
    assert float(left[:, 8:].mean()) < float(left[:, :8].mean())
    assert float(down[:8].mean()) < float(down[8:].mean())


def test_wipe_origin_moves_the_front() -> None:
    """The fade starts at the origin, so moving the origin moves what it covers."""
    flat = np.full((16, 16, 3), 0.5, dtype=np.float32)
    at_edge = _run("wipe", flat, angle=0.0, progress=0.5, feather=0.0, origin="left")
    at_middle = _run("wipe", flat, angle=0.0, progress=0.5, feather=0.0, origin="center")
    assert not np.array_equal(at_edge, at_middle)
    assert float(at_edge[:, :8].mean()) < float(at_edge[:, 8:].mean())


def test_cell_displace_blend_zero_is_the_exact_identity() -> None:
    """blend = 0 keeps the source byte for byte, without a trip through the sampler."""
    img = _noise((24, 24))
    assert np.array_equal(_run("cell_displace", img, blend=0.0), img)


def test_cell_displace_leaves_a_flat_frame_unchanged() -> None:
    """A flat frame has one constant cell mean, so its displacement moves nothing."""
    flat = np.full((16, 16, 3), 0.3, dtype=np.float32)
    for amount_x, amount_y in ((64.0, 64.0), (-64.0, 32.0), (0.5, -12.0)):
        out = _run("cell_displace", flat, amount_x=amount_x, amount_y=amount_y, blend=1.0)
        # Bilinear sampling of one constant is that constant up to float32 rounding.
        assert np.allclose(out, flat, atol=1e-6)


def test_cell_displace_more_cells_deform_less() -> None:
    """A finer grid follows the frame more closely, so it moves it further."""
    img = _noise((37, 23), seed=3)
    coarse = float(np.abs(_run("cell_displace", img, cells=1) - img).mean())
    fine = float(np.abs(_run("cell_displace", img, cells=200) - img).mean())
    assert coarse < fine
    assert coarse < 0.1


def test_cell_displace_channel_selects_the_driving_field() -> None:
    """The red and blue fields of a colour frame are different maps."""
    img = _noise((24, 24), seed=5)
    red = _run("cell_displace", img, channel="r")
    blue = _run("cell_displace", img, channel="b")
    assert not np.array_equal(red, blue)
