"""Tests for Lot P1.1: opacity, blend modes and procedural masks."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import numpy as np
import pytest

import lattice.effects  # noqa: F401
from lattice import color, mask, registry
from lattice.blend import BLEND_MODES, blend_rgb, compose_effect
from lattice.cache import prepare_key
from lattice.modes.glitch.stack import EffectStack
from lattice.pipeline import EffectInstance, PipelineSpec, render
from lattice.preset import from_json, from_pipeline_spec, to_json, to_pipeline_spec
from lattice.registry import EffectInfo

ROOT = Path(__file__).resolve().parents[1]


def _rgb(height: int = 5, width: int = 6, seed: int = 2) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return np.ascontiguousarray(rng.random((height, width, 3), dtype=np.float32))


def _rgba(height: int = 5, width: int = 6, seed: int = 3) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return np.ascontiguousarray(rng.random((height, width, 4), dtype=np.float32))


def _formula(base: np.ndarray, top: np.ndarray, mode: str) -> np.ndarray:
    base = np.asarray(base, dtype=np.float32)
    top = np.asarray(top, dtype=np.float32)
    if mode == "normal":
        return top
    if mode == "multiply":
        return base * top
    if mode == "screen":
        return 1.0 - (1.0 - base) * (1.0 - top)
    if mode == "overlay":
        return np.where(base < 0.5, 2.0 * base * top, 1.0 - 2.0 * (1.0 - base) * (1.0 - top))
    if mode == "difference":
        return np.abs(base - top)
    if mode == "lighten":
        return np.maximum(base, top)
    return np.minimum(base, top)


def test_blend_modes_constant_matches_spec() -> None:
    assert BLEND_MODES == (
        "normal",
        "multiply",
        "screen",
        "overlay",
        "difference",
        "lighten",
        "darken",
    )


@pytest.mark.parametrize("mode", BLEND_MODES)
def test_blend_rgb_formulas_are_vectorised_float32(mode: str) -> None:
    base = _rgb()
    top = _rgb(seed=9)
    out = blend_rgb(base, top, mode)
    assert out.shape == base.shape
    assert out.dtype == np.float32
    assert out.flags.c_contiguous
    assert out.min() >= 0.0 and out.max() <= 1.0
    assert np.allclose(out, np.clip(_formula(base, top, mode), 0.0, 1.0), atol=1e-6)


def test_blend_rgb_rejects_unknown_mode_and_shape_mismatch() -> None:
    base = _rgb()
    with pytest.raises(ValueError):
        blend_rgb(base, base, "bogus")
    with pytest.raises(ValueError):
        blend_rgb(base, base[:, :, :1])
    with pytest.raises(ValueError):
        blend_rgb(base, _rgb(height=4))
    with pytest.raises(ValueError):
        blend_rgb(base[:, :, :2], base[:, :, :2])


def test_compose_effect_fast_path_returns_after_untouched() -> None:
    before = _rgb()
    after = _rgb(seed=8)
    out = compose_effect(before, after)
    assert out is after
    assert np.array_equal(out, after)


def test_compose_effect_zero_opacity_returns_intact_before() -> None:
    before = _rgb()
    after = _rgb(seed=8)
    original = before.copy()
    out = compose_effect(before, after, opacity=0.0, blend_mode="multiply")
    assert np.array_equal(out, before)
    assert np.array_equal(before, original)
    out[0, 0, 0] = 1.0 - out[0, 0, 0]
    assert np.array_equal(before, original)


def test_compose_effect_validates_opacity() -> None:
    before = _rgb()
    after = _rgb(seed=8)
    for bad in (True, False, np.bool_(True), -0.1, 1.1, float("nan"), float("inf"), "0.5"):
        with pytest.raises(ValueError):
            compose_effect(before, after, opacity=bad)  # type: ignore[arg-type]
    for good in (0, 0.0, 0.5, 1, 1.0, np.float32(0.25)):
        assert compose_effect(before, after, opacity=good).shape == before.shape


def test_compose_effect_validates_blend_mode_and_shapes() -> None:
    before = _rgb()
    after = _rgb(seed=8)
    for bad in ("bogus", None, 3, ""):
        with pytest.raises(ValueError):
            compose_effect(before, after, blend_mode=bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        compose_effect(before, after[:, :, :1])
    with pytest.raises(ValueError):
        compose_effect(before, _rgb(height=4))
    wrong_mask = np.zeros((before.shape[0] + 1, before.shape[1]), dtype=np.float32)
    with pytest.raises(ValueError):
        compose_effect(before, after, mask_plane=wrong_mask)


def test_compose_effect_rgb_opacity_and_mask_are_linear_mixes() -> None:
    before = _rgb()
    after = _rgb(seed=8)
    blended = blend_rgb(before, after, "normal")
    expected = 0.75 * before + 0.25 * blended
    out = compose_effect(before, after, opacity=0.25)
    assert out.dtype == np.float32
    assert np.allclose(out, expected, atol=1e-6)

    plane = np.linspace(0.0, 1.0, before.shape[0] * before.shape[1], dtype=np.float32)
    plane = plane.reshape(before.shape[:2])
    weight = (0.5 * plane)[:, :, None]
    out_mask = compose_effect(before, after, opacity=0.5, mask_plane=plane)
    assert np.allclose(out_mask, (1.0 - weight) * before + weight * after, atol=1e-6)
    out_mask_1 = compose_effect(
        before, after, opacity=0.5, mask_plane=plane[:, :, None]
    )
    assert np.allclose(out_mask_1, out_mask, atol=1e-6)


def test_compose_effect_rgb_blend_mode_with_opacity() -> None:
    before = _rgb()
    after = _rgb(seed=8)
    mode = "multiply"
    blended = blend_rgb(before, after, mode)
    expected = 0.4 * before + 0.6 * blended
    out = compose_effect(before, after, opacity=0.6, blend_mode=mode)
    assert np.allclose(out, expected, atol=1e-6)


def test_compose_effect_rgba_normal_matches_mask_apply() -> None:
    before = _rgba()
    after = _rgba(seed=10)
    before[0, 0, 3] = 0.0
    after[0, 1, 3] = 0.0
    plane = np.linspace(0.0, 1.0, before.shape[0] * before.shape[1], dtype=np.float32)
    plane = plane.reshape(before.shape[:2])
    out = compose_effect(before, after, mask_plane=plane)
    expected = mask.apply(before, after, mask=plane)
    assert np.allclose(out, expected, atol=1e-6)


def test_compose_effect_rgba_interpolates_in_premultiplied_space() -> None:
    before = _rgba()
    after = _rgba(seed=10)
    out = compose_effect(before, after, opacity=0.5)
    pre = 0.5 * color.premultiply(before) + 0.5 * color.premultiply(after)
    expected = color.unpremultiply(pre.astype(np.float32))
    assert np.allclose(out, expected, atol=1e-6)
    assert out.shape == before.shape and out.dtype == np.float32


def test_compose_effect_rgba_hidden_base_does_not_darken_blend_mode() -> None:
    before = np.zeros((2, 2, 4), dtype=np.float32)
    before[0, 0] = [0.7, 0.2, 0.1, 0.0]
    before[0, 1] = [0.2, 0.4, 0.6, 1.0]
    before[1, 0] = [0.5, 0.5, 0.5, 0.5]
    before[1, 1] = [0.1, 0.2, 0.3, 0.0]
    after = np.zeros_like(before)
    after[:, :, :3] = [1.0, 0.0, 0.0]
    after[:, :, 3] = 1.0
    out = compose_effect(before, after, opacity=0.5, blend_mode="multiply")
    assert np.allclose(out[0, 0, :3], [1.0, 0.0, 0.0], atol=1e-6)
    assert out[0, 0, 3] == pytest.approx(0.5, abs=1e-6)
    assert np.all(np.isfinite(out))


def test_compose_effect_rgba_zero_mask_keeps_hidden_colour_exactly() -> None:
    before = _rgba()
    before[0, 0] = [0.8, 0.4, 0.2, 0.0]
    after = _rgba(seed=12)
    plane = np.zeros(before.shape[:2], dtype=np.float32)
    out = compose_effect(before, after, opacity=0.8, blend_mode="screen", mask_plane=plane)
    assert np.array_equal(out, before)


def _gradient_image(height: int = 8, width: int = 256) -> np.ndarray:
    ramp = np.linspace(0.0, 1.0, width, dtype=np.float32)
    row = np.repeat(ramp[None, :, None], 3, axis=2)
    return np.ascontiguousarray(np.repeat(row, height, axis=0))


def test_from_luminance_selects_band_with_soft_edges() -> None:
    image = _gradient_image()
    plane = mask.from_luminance(image, low=0.25, high=0.75, feather=0.1)
    assert plane.shape == image.shape[:2]
    assert plane.dtype == np.float32
    assert plane.min() >= 0.0 and plane.max() <= 1.0
    row = plane[0]
    lum = np.linspace(0.0, 1.0, image.shape[1], dtype=np.float32)
    assert np.allclose(row[(lum >= 0.25) & (lum <= 0.75)], 1.0, atol=1e-5)
    assert np.all(row[lum <= 0.15] <= 1e-5)
    assert np.all(row[lum >= 0.85] <= 1e-5)
    mid = row[int(np.argmin(np.abs(lum - 0.2)))]
    assert 0.0 < mid < 1.0
    assert np.all(np.diff(row[lum <= 0.25]) >= -1e-6)
    assert np.all(np.diff(row[lum >= 0.75]) <= 1e-6)


def test_from_luminance_default_selects_everything_and_feather_zero_is_hard() -> None:
    image = _gradient_image()
    assert np.allclose(mask.from_luminance(image), 1.0)
    hard = mask.from_luminance(image, low=0.2, high=0.8, feather=0.0)
    lum = np.linspace(0.0, 1.0, image.shape[1], dtype=np.float32)
    expected = ((lum >= 0.2) & (lum <= 0.8)).astype(np.float32)
    assert np.allclose(hard[0], expected)


def test_from_luminance_invert_and_rgba_transparency() -> None:
    image = _gradient_image(height=2)
    rgba = np.concatenate(
        [image, np.ones((2, image.shape[1], 1), dtype=np.float32)], axis=2
    )
    rgba[0, 0, 3] = 0.0
    rgba[0, 1, 3] = 1e-5
    plain = mask.from_luminance(rgba, low=0.25, high=0.75, feather=0.0)
    assert plain[0, 0] == 0.0 and plain[0, 1] == 0.0
    inverted = mask.from_luminance(rgba, low=0.25, high=0.75, feather=0.0, invert=True)
    assert inverted[0, 0] == 0.0 and inverted[0, 1] == 0.0
    assert np.allclose(inverted[1], 1.0 - plain[1], atol=1e-6)


def test_from_luminance_rejects_invalid_arguments() -> None:
    image = _gradient_image()
    with pytest.raises(ValueError):
        mask.from_luminance(image, low=0.8, high=0.2)
    with pytest.raises(ValueError):
        mask.from_luminance(image, feather=-0.1)
    with pytest.raises(ValueError):
        mask.from_luminance(image, low=float("nan"))
    with pytest.raises(ValueError):
        mask.from_luminance(image[:, :, :2])


def _step_image() -> np.ndarray:
    image = np.zeros((24, 32, 3), dtype=np.float32)
    image[:, 16:] = 1.0
    return image


def test_from_edges_flat_is_zero_and_step_is_detected() -> None:
    flat = np.full((16, 16, 3), 0.4, dtype=np.float32)
    assert np.all(mask.from_edges(flat) == 0.0)
    step = _step_image()
    edges = mask.from_edges(step, threshold=0.2, feather=0.05)
    assert edges.shape == step.shape[:2]
    assert edges.dtype == np.float32
    assert edges.min() >= 0.0 and edges.max() <= 1.0
    assert edges.max() > 0.5
    assert np.all(edges[:, 0] == 0.0)
    assert np.all(edges[:, -1] == 0.0)
    higher = mask.from_edges(step, threshold=0.8, feather=0.05)
    assert higher.mean() <= edges.mean()


def test_from_edges_invert_hard_and_rgba_transparency() -> None:
    step = _step_image()
    edges = mask.from_edges(step)
    inverted = mask.from_edges(step, invert=True)
    assert np.allclose(inverted, 1.0 - edges, atol=1e-6)
    hard = mask.from_edges(step, threshold=0.2, feather=0.0)
    assert np.all((hard == 0.0) | (hard == 1.0))
    rgba = np.concatenate([step, np.ones((24, 32, 1), dtype=np.float32)], axis=2)
    rgba[0, 0, 3] = 0.0
    out = mask.from_edges(rgba)
    assert out[0, 0] == 0.0
    assert mask.from_edges(rgba, invert=True)[0, 0] == 0.0


def test_from_edges_rejects_invalid_arguments() -> None:
    step = _step_image()
    with pytest.raises(ValueError):
        mask.from_edges(step, threshold=-0.1)
    with pytest.raises(ValueError):
        mask.from_edges(step, threshold=1.5)
    with pytest.raises(ValueError):
        mask.from_edges(step, feather=-0.1)
    with pytest.raises(ValueError):
        mask.from_edges(step, threshold=float("inf"))


def test_from_blocks_is_binary_deterministic_and_block_aligned() -> None:
    shape = (37, 50)
    plane = mask.from_blocks(shape, cell_size=8, density=0.5, seed=3)
    assert plane.shape == shape
    assert plane.dtype == np.float32
    assert set(np.unique(plane)).issubset({0.0, 1.0})
    same = mask.from_blocks(shape, cell_size=8, density=0.5, seed=3)
    assert np.array_equal(plane, same)
    different = mask.from_blocks(shape, cell_size=8, density=0.5, seed=4)
    assert not np.array_equal(plane, different)
    block = plane[:8, :8]
    assert np.all(block == block[0, 0])
    assert np.all(plane[:8, 48:] == plane[0, 48])
    assert np.all(mask.from_blocks(shape, cell_size=8, density=0.0, seed=1) == 0.0)
    assert np.all(mask.from_blocks(shape, cell_size=8, density=1.0, seed=1) == 1.0)
    large = mask.from_blocks((200, 200), cell_size=10, density=0.5, seed=7)
    assert abs(float(large.mean()) - 0.5) < 0.1


def test_from_blocks_rejects_invalid_arguments() -> None:
    for bad_shape in ((0, 4), (4, 0), (4,), (4, 4, 4), (True, 4), (-1, 4)):
        with pytest.raises(ValueError):
            mask.from_blocks(bad_shape)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        mask.from_blocks((8, 8), cell_size=0)
    with pytest.raises(ValueError):
        mask.from_blocks((8, 8), cell_size=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        mask.from_blocks((8, 8), density=-0.1)
    with pytest.raises(ValueError):
        mask.from_blocks((8, 8), density=1.1)
    with pytest.raises(ValueError):
        mask.from_blocks((8, 8), density=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        mask.from_blocks((8, 8), seed=-1)


def test_no_scoped_module_imports_pyside6() -> None:
    files = [
        ROOT / "lattice" / "blend.py",
        ROOT / "lattice" / "mask.py",
        ROOT / "lattice" / "pipeline.py",
        ROOT / "lattice" / "modes" / "glitch" / "stack.py",
        ROOT / "lattice" / "preset.py",
        ROOT / "lattice" / "cache.py",
    ]
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert not any(alias.name.startswith("PySide6") for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("PySide6")


def _register_effect(monkeypatch: pytest.MonkeyPatch, identifier: str, fn) -> None:
    monkeypatch.setitem(
        registry._EFFECTS,
        identifier,
        EffectInfo(id=identifier, name=identifier, params=(), fn=fn),
    )


def _invert(img, params, rng):
    return np.ascontiguousarray(1.0 - img, dtype=np.float32)


def test_pipeline_applies_opacity_and_blend_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    _register_effect(monkeypatch, "test_p1_invert", _invert)
    src = _rgb(height=12, width=10, seed=5)
    base_spec = dict(algorithm_id=None, palette=None)

    plain = render(src, PipelineSpec(**base_spec, post_effects=[EffectInstance("test_p1_invert")]))
    assert np.array_equal(plain, color.to_rgb8(1.0 - src))

    mixed = render(
        src,
        PipelineSpec(
            **base_spec,
            post_effects=[EffectInstance("test_p1_invert", opacity=0.25)],
        ),
    )
    expected = color.to_rgb8(np.clip(0.75 * src + 0.25 * (1.0 - src), 0.0, 1.0))
    assert np.array_equal(mixed, expected)

    pre_mixed = render(
        src,
        PipelineSpec(
            **base_spec,
            pre_effects=[EffectInstance("test_p1_invert", opacity=0.5)],
        ),
    )
    assert np.array_equal(pre_mixed, color.to_rgb8(np.full(src.shape, 0.5, np.float32)))

    multiplied = render(
        src,
        PipelineSpec(
            **base_spec,
            post_effects=[
                EffectInstance("test_p1_invert", blend_mode="multiply")
            ],
        ),
    )
    assert np.array_equal(multiplied, color.to_rgb8(np.clip(src * (1.0 - src), 0.0, 1.0)))


def test_pipeline_validates_effect_opacity_and_blend_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register_effect(monkeypatch, "test_p1_invert_again", _invert)
    src = _rgb(height=6, width=6)
    spec = PipelineSpec(
        algorithm_id=None,
        palette=None,
        post_effects=[EffectInstance("test_p1_invert_again", opacity=1.5)],
    )
    with pytest.raises(ValueError):
        render(src, spec)
    bad_mode = PipelineSpec(
        algorithm_id=None,
        palette=None,
        post_effects=[EffectInstance("test_p1_invert_again", blend_mode="bogus")],
    )
    with pytest.raises(ValueError):
        render(src, bad_mode)


def test_pipeline_default_effect_fields_skip_composition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register_effect(monkeypatch, "test_p1_invert_spy", _invert)
    calls: list[tuple] = []
    import lattice.pipeline as pipeline_module

    original = pipeline_module.compose_effect

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(pipeline_module, "compose_effect", spy)
    src = _rgb(height=5, width=5)
    spec = PipelineSpec(
        algorithm_id=None,
        palette=None,
        post_effects=[EffectInstance("test_p1_invert_spy")],
    )
    assert np.array_equal(
        render(src, spec), color.to_rgb8(1.0 - src)
    )
    assert calls == []


def test_pipeline_rgba_effect_opacity_keeps_alpha(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _register_effect(monkeypatch, "test_p1_rgba_invert", _invert)
    src = np.zeros((6, 7, 4), dtype=np.float32)
    src[:, :, :3] = _rgb(height=6, width=7, seed=14)
    src[::2, ::2, 3] = 1.0
    out = render(
        src,
        PipelineSpec(
            algorithm_id=None,
            palette=None,
            post_effects=[EffectInstance("test_p1_rgba_invert", opacity=0.5)],
        ),
        preserve_alpha=True,
    )
    assert out.shape == (6, 7, 4)
    assert np.all(out[src[:, :, 3] == 0.0, 3] == 0)
    assert np.all(out[src[:, :, 3] == 1.0, 3] == 255)
    assert np.any(
        out[:, :, :3] != color.to_rgba8(np.ascontiguousarray(1.0 - src))[:, :, :3]
    )


def test_effect_stack_opacity_and_blend_mode_round_trip() -> None:
    stack = EffectStack()
    stack.add("noise", {"amount": 0.2}, "gate")
    stack.add("crt")
    entry = stack.to_entries()[0]
    assert set(entry) == {"name", "params", "enabled", "mask", "stage"}
    stack.set_opacity(0, 0.4)
    stack.set_blend_mode(0, "multiply")
    entries = stack.to_entries()
    assert entries[0]["opacity"] == pytest.approx(0.4)
    assert entries[0]["blend_mode"] == "multiply"
    assert "opacity" not in entries[1] and "blend_mode" not in entries[1]
    rebuilt = EffectStack.from_entries(entries)
    slots = rebuilt.slots()
    assert slots[0].instance.opacity == pytest.approx(0.4)
    assert slots[0].instance.blend_mode == "multiply"
    assert slots[0].mask_id == "gate"
    assert slots[1].instance.opacity == 1.0
    assert slots[1].instance.blend_mode == "normal"
    defaults = EffectStack.from_entries([
        {"name": "crt", "params": {}, "enabled": True, "mask": None, "stage": "post"}
    ])
    assert defaults.slots()[0].instance.opacity == 1.0
    assert defaults.slots()[0].instance.blend_mode == "normal"


def test_effect_stack_validates_opacity_and_blend_mode() -> None:
    stack = EffectStack()
    stack.add("noise")
    for bad in (True, -0.1, 1.1, float("nan"), float("inf"), "0.5"):
        with pytest.raises(ValueError):
            stack.set_opacity(0, bad)  # type: ignore[arg-type]
    assert stack.slots()[0].instance.opacity == 1.0
    with pytest.raises(ValueError):
        stack.set_blend_mode(0, "bogus")
    assert stack.slots()[0].instance.blend_mode == "normal"
    with pytest.raises(ValueError):
        EffectStack.from_entries([{"name": "noise", "opacity": 1.5}])
    with pytest.raises(ValueError):
        EffectStack.from_entries([{"name": "noise", "blend_mode": "bogus"}])
    with pytest.raises(ValueError):
        EffectStack.from_entries([{"name": "noise", "opacity": True}])


def test_preset_round_trips_opacity_and_blend_mode_omitting_defaults() -> None:
    spec = PipelineSpec(
        algorithm_id=None,
        palette=None,
        post_effects=[
            EffectInstance("noise", {"amount": 0.2}, opacity=0.4, blend_mode="screen"),
            EffectInstance("crt"),
        ],
    )
    saved_preset = from_pipeline_spec(spec)
    saved = json.loads(to_json(saved_preset))
    entries = {entry["name"]: entry for entry in saved["effects"]}
    assert entries["noise"]["opacity"] == pytest.approx(0.4)
    assert entries["noise"]["blend_mode"] == "screen"
    assert "opacity" not in entries["crt"]
    assert "blend_mode" not in entries["crt"]

    reloaded = from_json(to_json(saved_preset))
    rebuilt = to_pipeline_spec(reloaded)
    assert len(rebuilt.post_effects) == 2
    assert rebuilt.post_effects[0].opacity == pytest.approx(0.4)
    assert rebuilt.post_effects[0].blend_mode == "screen"
    assert rebuilt.post_effects[1].opacity == 1.0
    assert rebuilt.post_effects[1].blend_mode == "normal"
    assert from_json(to_json(reloaded)) == reloaded


def test_preset_loads_v3_opacity_and_validates_it() -> None:
    text = json.dumps({
        "version": 3,
        "effects": [
            {
                "name": "noise",
                "params": {"amount": 0.2},
                "enabled": True,
                "stage": "post",
                "opacity": 0.3,
                "blend_mode": "lighten",
            }
        ],
    })
    spec = to_pipeline_spec(from_json(text))
    assert spec.post_effects[0].opacity == pytest.approx(0.3)
    assert spec.post_effects[0].blend_mode == "lighten"
    bad_opacity = json.dumps({"version": 3, "effects": [{"name": "noise", "opacity": 2.0}]})
    with pytest.raises(ValueError):
        to_pipeline_spec(from_json(bad_opacity))
    bad_blend = json.dumps({"version": 3, "effects": [{"name": "noise", "blend_mode": "x"}]})
    with pytest.raises(ValueError):
        to_pipeline_spec(from_json(bad_blend))
    bool_opacity = json.dumps({"version": 3, "effects": [{"name": "noise", "opacity": True}]})
    with pytest.raises(ValueError):
        to_pipeline_spec(from_json(bool_opacity))


def test_preset_zero_opacity_is_kept_and_legacy_effects_round_trip() -> None:
    spec = PipelineSpec(
        algorithm_id=None,
        palette=None,
        pre_effects=[EffectInstance("noise", opacity=0.0, blend_mode="darken")],
    )
    saved = json.loads(to_json(from_pipeline_spec(spec)))
    assert saved["effects"][0]["opacity"] == 0.0
    assert saved["effects"][0]["blend_mode"] == "darken"
    legacy = json.dumps({
        "version": 2,
        "pre_effects": [
            {"effect_id": "noise", "params": {}, "enabled": True, "opacity": 0.25,
             "blend_mode": "overlay"}
        ],
    })
    loaded = from_json(legacy)
    rebuilt = to_pipeline_spec(loaded)
    assert rebuilt.pre_effects[0].opacity == pytest.approx(0.25)
    assert rebuilt.pre_effects[0].blend_mode == "overlay"
    assert json.loads(to_json(loaded))["effects"][0]["opacity"] == pytest.approx(0.25)


def test_cache_prepare_key_covers_pre_effect_opacity_and_blend_mode() -> None:
    src = _rgb(height=8, width=8)
    base = PipelineSpec(
        algorithm_id=None,
        palette=None,
        pre_effects=[EffectInstance("noise", {"amount": 0.5})],
    )
    base_key = prepare_key(src, base, None)
    same = PipelineSpec(
        algorithm_id=None,
        palette=None,
        pre_effects=[
            EffectInstance("noise", {"amount": 0.5}, opacity=1.0, blend_mode="normal")
        ],
    )
    assert prepare_key(src, same, None) == base_key

    opacity_spec = PipelineSpec(
        algorithm_id=None,
        palette=None,
        pre_effects=[EffectInstance("noise", {"amount": 0.5}, opacity=0.5)],
    )
    other_opacity = PipelineSpec(
        algorithm_id=None,
        palette=None,
        pre_effects=[EffectInstance("noise", {"amount": 0.5}, opacity=0.6)],
    )
    blend_spec = PipelineSpec(
        algorithm_id=None,
        palette=None,
        pre_effects=[
            EffectInstance("noise", {"amount": 0.5}, blend_mode="multiply")
        ],
    )
    assert prepare_key(src, opacity_spec, None) != base_key
    assert prepare_key(src, opacity_spec, None) != prepare_key(src, other_opacity, None)
    assert prepare_key(src, blend_spec, None) != base_key

    disabled_a = PipelineSpec(
        algorithm_id=None,
        palette=None,
        pre_effects=[
            EffectInstance("noise", {"amount": 0.5}, enabled=False, opacity=0.2,
                           blend_mode="screen")
        ],
    )
    disabled_b = PipelineSpec(
        algorithm_id=None,
        palette=None,
        pre_effects=[
            EffectInstance("noise", {"amount": 0.5}, enabled=False, opacity=0.9,
                           blend_mode="darken")
        ],
    )
    assert prepare_key(src, disabled_a, None) == prepare_key(src, disabled_b, None)

    post_a = PipelineSpec(
        algorithm_id=None,
        palette=None,
        post_effects=[EffectInstance("noise", opacity=0.2, blend_mode="screen")],
    )
    post_b = PipelineSpec(
        algorithm_id=None,
        palette=None,
        post_effects=[EffectInstance("noise", opacity=0.7, blend_mode="darken")],
    )
    assert prepare_key(src, post_a, None) == prepare_key(src, post_b, None)


def test_legacy_presets_round_trip_opacity_and_blend_mode() -> None:
    from lattice import presets as legacy_presets

    spec = PipelineSpec(
        pre_effects=[
            EffectInstance("noise", {"amount": 0.2}),
            EffectInstance("noise", {"amount": 0.3}, opacity=0.4, blend_mode="overlay"),
        ],
        post_effects=[EffectInstance("crt")],
    )
    saved = json.loads(legacy_presets.to_json(spec))
    assert "opacity" not in saved["pre_effects"][0]
    assert "blend_mode" not in saved["pre_effects"][0]
    assert saved["pre_effects"][1]["opacity"] == pytest.approx(0.4)
    assert saved["pre_effects"][1]["blend_mode"] == "overlay"
    assert "opacity" not in saved["post_effects"][0]
    assert "blend_mode" not in saved["post_effects"][0]

    rebuilt = legacy_presets.from_json(legacy_presets.to_json(spec))
    assert rebuilt.pre_effects[0].opacity == 1.0
    assert rebuilt.pre_effects[0].blend_mode == "normal"
    assert rebuilt.pre_effects[1].opacity == pytest.approx(0.4)
    assert rebuilt.pre_effects[1].blend_mode == "overlay"
    assert rebuilt.post_effects[0].opacity == 1.0
    assert rebuilt.post_effects[0].blend_mode == "normal"

    legacy = json.dumps({
        "version": 2,
        "pre_effects": [{"effect_id": "noise", "params": {}, "enabled": True}],
        "post_effects": [{"effect_id": "crt", "opacity": 0.25, "blend_mode": "darken"}],
    })
    loaded = legacy_presets.from_json(legacy)
    assert loaded.pre_effects[0].opacity == 1.0
    assert loaded.pre_effects[0].blend_mode == "normal"
    assert loaded.post_effects[0].opacity == pytest.approx(0.25)
    assert loaded.post_effects[0].blend_mode == "darken"
    assert "opacity" not in json.loads(legacy_presets.to_json(loaded))["pre_effects"][0]

    for bad in (1.5, -0.1, True, "0.5"):
        entry = json.dumps({
            "version": 2,
            "pre_effects": [{"effect_id": "noise", "opacity": bad}],
        })
        with pytest.raises(ValueError):
            legacy_presets.from_json(entry)
    with pytest.raises(ValueError):
        legacy_presets.from_json(json.dumps({
            "version": 2,
            "post_effects": [{"effect_id": "crt", "blend_mode": "bogus"}],
        }))


def test_glitch_document_applies_opacity_and_blend_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    from lattice.modes.glitch import document

    _register_effect(monkeypatch, "test_p1_doc_invert", _invert)
    src = _rgb(height=8, width=8, seed=5)
    inverted = np.ascontiguousarray(1.0 - src, dtype=np.float32)
    base = dict(algorithm_id=None, palette=None)

    mixed = document.render_rgb8(
        src,
        PipelineSpec(
            **base,
            post_effects=[EffectInstance("test_p1_doc_invert", opacity=0.25)],
        ),
    )
    assert np.array_equal(
        mixed, color.to_rgb8(np.clip(0.75 * src + 0.25 * inverted, 0.0, 1.0))
    )

    multiplied = document.render_rgb8(
        src,
        PipelineSpec(
            **base,
            post_effects=[
                EffectInstance("test_p1_doc_invert", blend_mode="multiply")
            ],
        ),
    )
    assert np.array_equal(
        multiplied, color.to_rgb8(np.clip(src * inverted, 0.0, 1.0))
    )

    plane = np.linspace(0.0, 1.0, 64, dtype=np.float32).reshape(8, 8)
    ctx = document.RenderContext(mask_ids=("gate",), masks={"gate": plane})

    masked_mixed = document.render_rgb8(
        src,
        PipelineSpec(
            **base,
            post_effects=[EffectInstance("test_p1_doc_invert", opacity=0.5)],
        ),
        context=ctx,
    )
    weight = (0.5 * plane)[:, :, None]
    assert np.array_equal(
        masked_mixed,
        color.to_rgb8(np.clip((1.0 - weight) * src + weight * inverted, 0.0, 1.0)),
    )

    masked_blended = document.render_rgb8(
        src,
        PipelineSpec(
            **base,
            post_effects=[
                EffectInstance("test_p1_doc_invert", blend_mode="multiply")
            ],
        ),
        context=ctx,
    )
    weight = plane[:, :, None]
    assert np.array_equal(
        masked_blended,
        color.to_rgb8(np.clip((1.0 - weight) * src + weight * (src * inverted), 0.0, 1.0)),
    )


def test_from_blocks_huge_cell_size_does_not_allocate() -> None:
    plane = mask.from_blocks((8, 8), cell_size=10**9, density=0.5, seed=3)
    assert plane.shape == (8, 8)
    assert plane.dtype == np.float32
    assert set(np.unique(plane)).issubset({0.0, 1.0})
    assert np.all(plane == plane[0, 0])
    listed = mask.from_blocks([8, 8], cell_size=10**9, density=0.5, seed=3)
    assert np.array_equal(listed, plane)


def test_compose_effect_sanitises_nan_and_inf_mask_plane() -> None:
    before = _rgb(height=2, width=2)
    after = _rgb(height=2, width=2, seed=9)
    plane = np.array([[np.nan, np.inf], [-np.inf, 0.5]], dtype=np.float32)
    out = compose_effect(before, after, opacity=1.0, blend_mode="multiply", mask_plane=plane)
    assert np.all(np.isfinite(out))
    weight = np.array([[0.0, 1.0], [0.0, 0.5]], dtype=np.float32)[:, :, None]
    expected = (1.0 - weight) * before + weight * blend_rgb(before, after, "multiply")
    assert np.allclose(out, expected, atol=1e-6)


def test_compose_effect_rgba_uses_w3c_blend_with_partial_base_alpha() -> None:
    before = np.zeros((1, 2, 4), dtype=np.float32)
    before[0, 0] = [0.2, 0.4, 0.6, 0.5]
    before[0, 1] = [0.8, 0.4, 0.2, 0.25]
    after = np.zeros_like(before)
    after[:, :, :3] = [0.5, 0.25, 0.75]
    after[0, 0, 3] = 1.0
    after[0, 1, 3] = 0.5
    mode = "multiply"
    out = compose_effect(before, after, opacity=1.0, blend_mode=mode)
    assert np.all(np.isfinite(out))
    alpha_b = before[:, :, 3:4]
    blended = blend_rgb(before[:, :, :3], after[:, :, :3], mode)
    expected_rgb = (1.0 - alpha_b) * after[:, :, :3] + alpha_b * blended
    assert np.allclose(out[:, :, :3], expected_rgb, atol=1e-6)
    assert np.allclose(out[:, :, 3], after[:, :, 3], atol=1e-6)
