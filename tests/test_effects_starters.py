"""Starter params and active_when declarations of the tone, glitch and mechanics effects."""

from __future__ import annotations

import warnings

import numpy as np
import pytest

import lattice.effects  # noqa: F401
from lattice.registry import get_effect, param_active, resolve_params, starter_params

IDS = (
    "gaussian_blur", "sharpen", "glow", "noise", "posterize", "scanlines", "rgb_shift",
    "chromatic_aberration", "jpeg_glitch", "channel_shift", "recolor", "halftone_cmyk",
    "pixel_sort", "cell_displace", "tile_mirror", "wipe",
)
PX_PARAMS = {
    "gaussian_blur": ("radius",), "sharpen": ("radius",), "glow": ("radius",),
    "scanlines": ("spacing", "thickness"), "rgb_shift": ("r_x", "r_y", "b_x", "b_y"),
    "chromatic_aberration": ("amount",), "channel_shift": ("amount",),
    "cell_displace": ("amount_x", "amount_y"), "tile_mirror": ("tile_w", "tile_h"),
    "wipe": ("feather",),
}


def _photo(seed: int = 3) -> np.ndarray:
    """Return a smooth coloured gradient with a bright blob and a little noise."""
    rng = np.random.default_rng(seed)
    ys, xs = np.mgrid[0:96, 0:128].astype(np.float32)
    img = np.stack([xs / 127, ys / 95, 1 - xs / 127], axis=2)
    img[30:50, 40:70] = 0.95
    return np.clip(img + 0.05 * rng.standard_normal(img.shape, dtype=np.float32), 0, 1)


@pytest.mark.parametrize("effect_id", IDS)
def test_starter_is_valid_and_visible(effect_id: str) -> None:
    """Every starter names real params and changes the image at once."""
    info = get_effect(effect_id)
    starter = starter_params(effect_id)
    assert starter and set(starter) <= {spec.id for spec in info.params}
    img = _photo()
    out = info.fn(img.copy(), resolve_params(info.params, starter), np.random.default_rng(0))
    assert float(np.abs(out - img).mean()) >= 0.01


@pytest.mark.parametrize(("effect_id", "ids"), sorted(PX_PARAMS.items()))
def test_pixel_sizes_are_marked_px(effect_id: str, ids: tuple[str, ...]) -> None:
    """Distances and sizes in pixels carry unit px so the pipeline scales them."""
    units = {spec.id: spec.unit for spec in get_effect(effect_id).params}
    assert all(units[param] == "px" for param in ids)


def test_recolor_params_depend_on_source_and_stops() -> None:
    """The palette is for source=palette, colour 3 and 4 need enough custom stops."""
    specs = {spec.id: spec for spec in get_effect("recolor").params}
    custom = resolve_params(tuple(specs.values()), {"source": "custom", "stops": 3})
    palette = resolve_params(tuple(specs.values()), {"source": "palette"})
    assert param_active(specs["color_3"], custom) and not param_active(specs["color_4"], custom)
    assert not param_active(specs["color_1"], palette) and param_active(specs["palette"], palette)
    assert not param_active(specs["palette"], custom)


def test_pixel_sort_saturation_key_emits_no_numpy_warning() -> None:
    """A black pixel (max = 0) no longer triggers a 0/0 RuntimeWarning."""
    img = np.zeros((4, 4, 3), dtype=np.float32)
    info = get_effect("pixel_sort")
    params = resolve_params(info.params, {"key": "saturation"})
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        info.fn(img, params, np.random.default_rng(0))
