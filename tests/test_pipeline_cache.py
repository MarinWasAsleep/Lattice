"""Tests for P0.2: two-stage PipelineCache, pipeline integration and RenderWorker wiring."""

from __future__ import annotations

import gc
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import fields

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np  # noqa: E402
import pytest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import lattice.cell as cell_module  # noqa: E402
import lattice.dither  # noqa: E402,F401
import lattice.effects  # noqa: E402,F401
import lattice.pipeline as pipeline  # noqa: E402
from lattice import color, registry  # noqa: E402
from lattice.cache import PipelineCache, _freeze  # noqa: E402
from lattice.cell import RenderStyle, register_renderer  # noqa: E402
from lattice.pipeline import (  # noqa: E402
    EffectInstance,
    PaletteSpec,
    PipelineSpec,
    render,
    render_with_palette,
)
from lattice.registry import AlgorithmInfo, EffectInfo  # noqa: E402
from lattice.types import ParamSpec  # noqa: E402
from lattice.ui.worker import (  # noqa: E402
    PREVIEW_CACHE_ENTRIES,
    PREVIEW_CACHE_MAX_BYTES,
    PREVIEW_STAGES,
    PreviewResult,
    RenderWorker,
)

BW = PaletteSpec(source="custom", colors=["#000000", "#FFFFFF"])
RGB4 = PaletteSpec(source="custom", colors=["#000000", "#FF0000", "#00FF00", "#FFFFFF"])


def _image(height: int = 32, width: int = 24, seed: int = 11) -> np.ndarray:
    """Return a deterministic float32 RGB test image."""
    rng = np.random.default_rng(seed)
    return np.ascontiguousarray(rng.random((height, width, 3), dtype=np.float32))


def _spec(**overrides) -> PipelineSpec:
    """Build a PipelineSpec defaulting to test_nearest and BW palette."""
    base: dict = {"algorithm_id": "test_nearest", "palette": BW}
    base.update(overrides)
    return PipelineSpec(**base)


def _nearest(img, palette, params):
    """Test algorithm: nearest palette colour."""
    return color.nearest_index(img, palette)


def _threshold(img, palette, params):
    """Test algorithm: simple red-channel threshold."""
    return (img[:, :, 0] >= params["level"]).astype(np.int32)


def _mutating_algo(img, palette, params):
    """Test algorithm that mutates its input image in-place after computing indices."""
    idx = color.nearest_index(img, palette)
    img[:] = 0.0
    return idx


def _invert(img, params, rng):
    """Test effect: invert channels."""
    return np.ascontiguousarray(1.0 - img, dtype=np.float32)


def _gain(img, params, rng):
    """Test effect: scale channels by gain."""
    return np.ascontiguousarray(np.clip(img * params["gain"], 0.0, 1.0), dtype=np.float32)


def _noise(img, params, rng):
    """Test effect: add seeded monochrome noise."""
    field = rng.random(img.shape[:2], dtype=np.float32)[:, :, None]
    return np.ascontiguousarray(np.clip(img + field * params["amount"], 0.0, 1.0), dtype=np.float32)


def _mutating_post(img, params, rng):
    """Test effect that mutates its input buffer in-place."""
    img[:, :, 0] = 1.0 - img[:, :, 0]
    return img


class _StyleStubRenderer:
    """Stub renderer whose output depends on RenderStyle options and a constant bias."""

    def __init__(self, name: str = "cache_stub", bias: float = 0.0) -> None:
        self.name = name
        self._bias = bias

    def cell_aspect(self) -> float:
        return 1.0

    def subgrid(self) -> tuple[int, int]:
        return (1, 1)

    def consumes(self) -> frozenset[str]:
        return frozenset({"index"})

    def render(self, grid, palette, style: RenderStyle):
        gain = float(style.options.get("gain", 1.0))
        rgb = np.clip(palette[grid.index] * gain + self._bias, 0.0, 1.0)
        up = color.upscale_nearest(
            rgb,
            grid.cell_w,
            (grid.rows * grid.cell_h, grid.cols * grid.cell_w),
        )
        return color.to_pil(color.to_rgb8(up))


@contextmanager
def _registered(renderer):
    """Temporarily register a stub renderer."""
    register_renderer(renderer)
    try:
        yield
    finally:
        cell_module._RENDERERS.pop(renderer.name, None)


@pytest.fixture(autouse=True)
def test_registry(monkeypatch: pytest.MonkeyPatch):
    """Register isolated test algorithms and effects."""
    algos = {
        "test_nearest": AlgorithmInfo("test_nearest", "test_nearest", "other", (), _nearest),
        "test_threshold": AlgorithmInfo(
            "test_threshold",
            "test_threshold",
            "other",
            (ParamSpec("level", "Level", "float", 0.5, 0.0, 1.0),),
            _threshold,
        ),
        "test_mutating_algo": AlgorithmInfo(
            "test_mutating_algo", "test_mutating_algo", "other", (), _mutating_algo
        ),
    }
    effects = {
        "test_invert": EffectInfo("test_invert", "test_invert", (), _invert),
        "test_gain": EffectInfo(
            "test_gain",
            "test_gain",
            (ParamSpec("gain", "Gain", "float", 0.5, 0.0, 2.0),),
            _gain,
        ),
        "test_noise": EffectInfo(
            "test_noise",
            "test_noise",
            (ParamSpec("amount", "Amount", "float", 0.3, 0.0, 1.0),),
            _noise,
        ),
        "test_mutating_post": EffectInfo(
            "test_mutating_post", "test_mutating_post", (), _mutating_post
        ),
    }
    for identifier, info in algos.items():
        monkeypatch.setitem(registry._ALGORITHMS, identifier, info)
    for identifier, info in effects.items():
        monkeypatch.setitem(registry._EFFECTS, identifier, info)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    """Return the shared offscreen QApplication."""
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        app = QApplication([])
    return app


def _count_stages(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Wrap pipeline._prepare and pipeline._quantise to count executions."""
    counts = {"prepare": 0, "quantise": 0}
    real_prepare = pipeline._prepare
    real_quantise = pipeline._quantise

    def spy_prepare(*args, **kwargs):
        counts["prepare"] += 1
        return real_prepare(*args, **kwargs)

    def spy_quantise(*args, **kwargs):
        counts["quantise"] += 1
        return real_quantise(*args, **kwargs)

    monkeypatch.setattr(pipeline, "_prepare", spy_prepare)
    monkeypatch.setattr(pipeline, "_quantise", spy_quantise)
    return counts


def test_pipeline_spec_schema_is_unchanged() -> None:
    """Decision D3: caching introduces no new field on PipelineSpec."""
    names = {item.name for item in fields(PipelineSpec)}
    assert "cache" not in names


def test_bit_identical_parity_across_modes_and_options() -> None:
    """Cached and uncached renders match bit-for-bit across all render configurations."""
    src = _image(37, 29)
    cache = PipelineCache(max_entries=16)
    explicit_palette = np.array([[0.0, 0.0, 0.0], [0.2, 0.7, 0.4], [1.0, 1.0, 1.0]], np.float32)

    specs = [
        _spec(),
        _spec(brightness=0.15, contrast=0.2, gamma=1.2, saturation=-0.3, pre_blur=1.5),
        _spec(auto_levels=True, fit_palette=True, color_metric="oklab", pixel_size=3),
        _spec(
            pre_effects=[EffectInstance("test_noise", {"amount": 0.25})],
            post_effects=[EffectInstance("test_invert")],
            seed=42,
        ),
        _spec(algorithm_id="test_threshold", algorithm_params={"level": 0.35}, palette=RGB4),
        PipelineSpec(
            algorithm_id=None,
            palette=None,
            brightness=-0.1,
            pre_effects=[EffectInstance("test_gain", {"gain": 0.8})],
            post_effects=[EffectInstance("test_noise", {"amount": 0.2})],
            seed=7,
        ),
    ]

    for spec in specs:
        expected = render(src, spec)
        first = render(src, spec, cache=cache)
        second = render(src, spec, cache=cache)
        assert np.array_equal(first, expected)
        assert np.array_equal(second, expected)

    spec_ms = _spec(pixel_size=2, post_effects=[EffectInstance("test_invert")])
    assert np.array_equal(
        render(src, spec_ms, max_side=16, cache=cache),
        render(src, spec_ms, max_side=16),
    )

    spec_pal = _spec(pixel_size=2, fit_palette=True)
    assert np.array_equal(
        render_with_palette(src, spec_pal, explicit_palette, cache=cache),
        render_with_palette(src, spec_pal, explicit_palette),
    )

    stub = _StyleStubRenderer("cache_parity_stub")
    with _registered(stub):
        style = RenderStyle(options={"gain": 0.6})
        assert np.array_equal(
            render(src, _spec(pixel_size=2), renderer=stub.name, style=style, cache=cache),
            render(src, _spec(pixel_size=2), renderer=stub.name, style=style),
        )


def test_level2_hit_when_only_post_effects_change(monkeypatch: pytest.MonkeyPatch) -> None:
    """Changing only post_effects skips both _prepare and _quantise."""
    src = _image()
    base = _spec(brightness=0.1, pixel_size=2)
    with_post = _spec(brightness=0.1, pixel_size=2, post_effects=[EffectInstance("test_invert")])
    with_other_post = _spec(
        brightness=0.1,
        pixel_size=2,
        post_effects=[EffectInstance("test_gain", {"gain": 0.4})],
    )
    expected_post = render(src, with_post)
    expected_other = render(src, with_other_post)

    counts = _count_stages(monkeypatch)
    cache = PipelineCache()

    out0 = render(src, base, cache=cache)
    assert counts == {"prepare": 1, "quantise": 1}
    assert cache.quantise_misses == 1
    assert cache.prepare_misses == 1

    out1 = render(src, with_post, cache=cache)
    assert counts == {"prepare": 1, "quantise": 1}
    assert cache.quantise_hits == 1
    assert not np.array_equal(out0, out1)
    assert np.array_equal(out1, expected_post)

    out2 = render(src, with_other_post, cache=cache)
    assert counts == {"prepare": 1, "quantise": 1}
    assert cache.quantise_hits == 2
    assert np.array_equal(out2, expected_other)


def test_seed_change_hits_without_pre_effects_and_invalidates_with_active_pre_effect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Re-rolling seed with only post-effects hits Level 2; an active pre-effect invalidates L1."""
    src = _image(24, 24)
    post_seed0 = _spec(post_effects=[EffectInstance("test_noise", {"amount": 0.6})], seed=0)
    post_seed42 = _spec(post_effects=[EffectInstance("test_noise", {"amount": 0.6})], seed=42)
    disabled_pre = _spec(
        pre_effects=[EffectInstance("test_noise", {"amount": 0.6}, enabled=False)],
        post_effects=[EffectInstance("test_noise", {"amount": 0.6})],
        seed=99,
    )
    active_pre_0 = _spec(pre_effects=[EffectInstance("test_noise", {"amount": 0.6})], seed=0)
    active_pre_7 = _spec(pre_effects=[EffectInstance("test_noise", {"amount": 0.6})], seed=7)

    want_post0 = render(src, post_seed0)
    want_post42 = render(src, post_seed42)
    want_disabled = render(src, disabled_pre)
    want_active0 = render(src, active_pre_0)
    want_active7 = render(src, active_pre_7)

    counts = _count_stages(monkeypatch)
    cache = PipelineCache()

    out0 = render(src, post_seed0, cache=cache)
    assert counts == {"prepare": 1, "quantise": 1}
    assert np.array_equal(out0, want_post0)

    # Seed changed with 0 enabled pre_effects -> Level 2 hit, post-effect still uses seed=42
    out42 = render(src, post_seed42, cache=cache)
    assert counts == {"prepare": 1, "quantise": 1}
    assert cache.quantise_hits == 1
    assert not np.array_equal(out0, out42)
    assert np.array_equal(out42, want_post42)

    # Disabled pre_effect counts as 0 active pre_effects -> still hits Level 2
    out_disabled = render(src, disabled_pre, cache=cache)
    assert counts == {"prepare": 1, "quantise": 1}
    assert cache.quantise_hits == 2
    assert np.array_equal(out_disabled, want_disabled)

    # Active pre_effect -> seed changes MUST invalidate Level 1
    got_active0 = render(src, active_pre_0, cache=cache)
    assert counts == {"prepare": 2, "quantise": 2}
    assert np.array_equal(got_active0, want_active0)

    got_active7 = render(src, active_pre_7, cache=cache)
    assert counts == {"prepare": 3, "quantise": 3}
    assert not np.array_equal(got_active0, got_active7)
    assert np.array_equal(got_active7, want_active7)


def test_level1_hit_when_only_quantise_parameters_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Changing algorithm_id, params, palette, metric, pixel_size or style hits Level 1."""
    src = _image()
    cache = PipelineCache()

    stub = _StyleStubRenderer("cache_level1_stub")
    with _registered(stub):
        first = _spec(algorithm_id="test_nearest", pixel_size=2)
        variants = [
            _spec(algorithm_id="test_threshold", algorithm_params={"level": 0.4}, pixel_size=2),
            _spec(algorithm_id="test_threshold", algorithm_params={"level": 0.7}, pixel_size=2),
            _spec(algorithm_id="test_nearest", pixel_size=4),
            _spec(algorithm_id="test_nearest", pixel_size=2, palette=RGB4),
            _spec(algorithm_id="test_nearest", pixel_size=2, fit_palette=True),
            _spec(algorithm_id="test_nearest", pixel_size=2, color_metric="linear"),
            _spec(
                algorithm_id="test_nearest",
                pixel_size=2,
                renderer=stub.name,
                renderer_style={"gain": 0.5},
            ),
            _spec(
                algorithm_id="test_nearest",
                pixel_size=2,
                renderer=stub.name,
                renderer_style={"gain": 0.8},
            ),
        ]
        expected = [render(src, variant) for variant in variants]

        counts = _count_stages(monkeypatch)
        render(src, first, cache=cache)
        assert counts == {"prepare": 1, "quantise": 1}

        for index, (variant, want) in enumerate(zip(variants, expected, strict=True), start=1):
            got = render(src, variant, cache=cache)
            assert counts["prepare"] == 1
            assert counts["quantise"] == 1 + index
            assert cache.prepare_hits == index
            assert np.array_equal(got, want)


def test_level1_invalidation_on_upstream_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Changing pre_effects, brightness, max_side or mutating src invalidates Level 1."""
    src = _image()
    base = _spec()
    counts = _count_stages(monkeypatch)
    cache = PipelineCache(max_entries=16)

    render(src, base, cache=cache)
    assert counts == {"prepare": 1, "quantise": 1}

    render(src, _spec(brightness=0.2), cache=cache)
    assert counts["prepare"] == 2

    render(src, _spec(pre_effects=[EffectInstance("test_invert")]), cache=cache)
    assert counts["prepare"] == 3

    render(src, base, max_side=16, cache=cache)
    assert counts["prepare"] == 4

    # In-place mutation of src (same id, shape, dtype) MUST invalidate
    src[0, 0, :] = 1.0 - src[0, 0, :]
    mutated = render(src, base, cache=cache)
    assert counts["prepare"] == 5
    assert np.array_equal(mutated, render(src, base))


def test_pre_effects_toggle_and_order_change_invalidate_level1(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Toggling enabled on a pre_effect or swapping two pre_effects invalidates Level 1."""
    src = np.full((12, 12, 3), 0.3, dtype=np.float32)
    enabled_one = _spec(pre_effects=[EffectInstance("test_invert", enabled=True)])
    disabled_one = _spec(pre_effects=[EffectInstance("test_invert", enabled=False)])
    order_ab = _spec(
        pre_effects=[EffectInstance("test_invert"), EffectInstance("test_gain", {"gain": 0.5})]
    )
    order_ba = _spec(
        pre_effects=[EffectInstance("test_gain", {"gain": 0.5}), EffectInstance("test_invert")]
    )
    want_enabled = render(src, enabled_one)
    want_disabled = render(src, disabled_one)
    want_ab = render(src, order_ab)
    want_ba = render(src, order_ba)

    counts = _count_stages(monkeypatch)
    cache = PipelineCache()

    assert np.array_equal(render(src, enabled_one, cache=cache), want_enabled)
    assert counts["prepare"] == 1

    # Disabling the pre-effect invalidates the enabled entry
    assert np.array_equal(render(src, disabled_one, cache=cache), want_disabled)
    assert counts["prepare"] == 2
    assert not np.array_equal(want_enabled, want_disabled)

    # Non-commuting pre_effects in order A-B vs B-A must not share a Level 1 key
    got_ab = render(src, order_ab, cache=cache)
    assert counts["prepare"] == 3
    assert np.array_equal(got_ab, want_ab)

    got_ba = render(src, order_ba, cache=cache)
    assert counts["prepare"] == 4
    assert np.array_equal(got_ba, want_ba)
    assert not np.array_equal(got_ab, got_ba)


def test_inplace_mutation_of_source_and_explicit_palette_invalidates() -> None:
    """In-place mutation of src or explicit palette produces updated output, never stale bytes."""
    src = np.zeros((8, 8, 3), dtype=np.float32)
    palette = np.array([[0.0, 0.0, 0.0], [1.0, 1.0, 1.0]], dtype=np.float32)
    cache = PipelineCache()
    spec = _spec()

    first = render_with_palette(src, spec, palette, cache=cache)
    assert np.all(first == 0)

    src[:] = 1.0
    second = render_with_palette(src, spec, palette, cache=cache)
    assert np.all(second == 255)

    palette[1] = [1.0, 0.0, 0.0]
    third = render_with_palette(src, spec, palette, cache=cache)
    assert np.all(third == np.array([255, 0, 0], dtype=np.uint8))


def test_mutating_downstream_effect_or_algorithm_never_corrupts_cache() -> None:
    """Cached buffers are immutable; mutating algorithms and post-effects cannot poison them."""
    src = _image(12, 12)
    cache = PipelineCache()

    base = _spec()
    clean_first = render(src, base, cache=cache)
    for entry in cache._prepare.values():
        assert not entry.image.flags.writeable
    for entry in cache._quantise.values():
        assert not entry.frame.flags.writeable

    mut_post = _spec(post_effects=[EffectInstance("test_mutating_post")])
    out_mut = render(src, mut_post, cache=cache)
    assert cache.quantise_hits == 1
    assert np.array_equal(out_mut, render(src, mut_post))
    assert np.array_equal(render(src, base, cache=cache), clean_first)

    mut_algo = _spec(algorithm_id="test_mutating_algo")
    out_algo = render(src, mut_algo, cache=cache)
    assert np.array_equal(out_algo, render(src, mut_algo))
    thresh = _spec(algorithm_id="test_threshold", algorithm_params={"level": 0.5})
    assert np.array_equal(render(src, thresh, cache=cache), render(src, thresh))


def test_reregistered_renderer_under_same_name_never_produces_false_hit() -> None:
    """Replacing a registered renderer under the same name invalidates Level 2 by identity."""
    src = np.full((12, 12, 3), 0.1, dtype=np.float32)
    cache = PipelineCache()
    spec = _spec(renderer="reused_stub_name", pixel_size=2)

    stub_a = _StyleStubRenderer("reused_stub_name", bias=0.0)
    with _registered(stub_a):
        out_a = render(src, spec, cache=cache)
        assert np.all(out_a == 0)
    del stub_a
    gc.collect()

    # Register a new stub with the exact same name and distinct output
    stub_b = _StyleStubRenderer("reused_stub_name", bias=1.0)
    with _registered(stub_b):
        expected_b = render(src, spec)
        out_b = render(src, spec, cache=cache)
        assert np.array_equal(out_b, expected_b)
        assert np.all(out_b == 255)
        assert not np.array_equal(out_a, out_b)
        # Second call with stub_b now hits Level 2
        hits_before = cache.quantise_hits
        assert np.array_equal(render(src, spec, cache=cache), expected_b)
        assert cache.quantise_hits == hits_before + 1


def test_explicit_style_argument_overrides_spec_renderer_style(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit style= overrides spec.renderer_style in both key and output."""
    src = _image(16, 16)
    stub = _StyleStubRenderer("style_override_stub")
    with _registered(stub):
        spec = _spec(pixel_size=2, renderer=stub.name, renderer_style={"gain": 0.2})
        override = RenderStyle(options={"gain": 0.9})
        want_spec = render(src, spec)
        want_override = render(src, spec, style=override)
        assert not np.array_equal(want_spec, want_override)

        counts = _count_stages(monkeypatch)
        cache = PipelineCache()

        got_spec = render(src, spec, cache=cache)
        assert counts == {"prepare": 1, "quantise": 1}
        assert np.array_equal(got_spec, want_spec)

        # Explicit style= conflicts with spec.renderer_style -> Level 1 hit, Level 2 miss
        got_override = render(src, spec, style=override, cache=cache)
        assert counts == {"prepare": 1, "quantise": 2}
        assert np.array_equal(got_override, want_override)

        # Repeating with the same override hits Level 2
        got_override_again = render(src, spec, style=override, cache=cache)
        assert counts == {"prepare": 1, "quantise": 2}
        assert cache.quantise_hits == 1
        assert np.array_equal(got_override_again, want_override)


def test_palette_keys_cover_order_builtin_and_extracted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cache keys respect palette.order, builtin name, and extracted parameters."""
    src = _image(24, 24, seed=3)

    # 1. palette.order sensitivity and validation
    pal_ord_a = PaletteSpec(source="custom", colors=["#000000", "#FFFFFF"], order=[0, 1])
    pal_ord_b = PaletteSpec(source="custom", colors=["#000000", "#FFFFFF"], order=[1, 0])
    pal_ord_bad = PaletteSpec(source="custom", colors=["#000000", "#FFFFFF"], order=[0, 5])

    # 2. builtin palette sensitivity + irrelevance of non-builtin fields
    pal_bw = PaletteSpec(source="builtin", name="bw", extract_k=4)
    pal_bw_noise = PaletteSpec(source="builtin", name="bw", extract_k=12, colors=["#123456"])
    pal_gb = PaletteSpec(source="builtin", name="gameboy")

    # 3. extracted palette sensitivity: extract_k, extract_method, locked
    pal_ext_k2 = PaletteSpec(source="extracted", extract_k=2, extract_method="kmeans")
    pal_ext_k4 = PaletteSpec(source="extracted", extract_k=4, extract_method="kmeans")
    pal_ext_mc = PaletteSpec(source="extracted", extract_k=4, extract_method="median_cut")
    pal_ext_locked = PaletteSpec(
        source="extracted", extract_k=4, extract_method="kmeans", locked=["#FF0000"]
    )

    specs = [
        _spec(palette=pal_ord_a),
        _spec(palette=pal_ord_b),
        _spec(palette=pal_bw),
        _spec(palette=pal_gb),
        _spec(palette=pal_ext_k2),
        _spec(palette=pal_ext_k4),
        _spec(palette=pal_ext_mc),
        _spec(palette=pal_ext_locked),
    ]
    expected = [render(src, item) for item in specs]

    counts = _count_stages(monkeypatch)
    cache = PipelineCache(max_entries=16)

    for index, (item, want) in enumerate(zip(specs, expected, strict=True), start=1):
        got = render(src, item, cache=cache)
        assert counts["prepare"] == 1
        assert counts["quantise"] == index
        assert np.array_equal(got, want)

    # Irrelevant fields on a builtin palette still hit Level 2
    hits_before = cache.quantise_hits
    got_bw_noise = render(src, _spec(palette=pal_bw_noise), cache=cache)
    assert cache.quantise_hits == hits_before + 1
    assert np.array_equal(got_bw_noise, expected[2])

    # Invalid palette.order must still raise ValueError instead of hitting a valid cache entry
    with pytest.raises(ValueError, match="palette order"):
        render(src, _spec(palette=pal_ord_bad), cache=cache)


def test_random_algorithm_seed_param_invalidates_level2_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Changing algorithm_params['seed'] on 'random' hits Level 1 and recomputes Level 2."""
    src = _image(24, 24, seed=5)
    spec_s1 = PipelineSpec(algorithm_id="random", algorithm_params={"seed": 1}, palette=BW)
    spec_s2 = PipelineSpec(algorithm_id="random", algorithm_params={"seed": 2}, palette=BW)
    want_s1 = render(src, spec_s1)
    want_s2 = render(src, spec_s2)
    assert not np.array_equal(want_s1, want_s2)

    counts = _count_stages(monkeypatch)
    cache = PipelineCache()

    got_s1 = render(src, spec_s1, cache=cache)
    assert counts == {"prepare": 1, "quantise": 1}
    assert np.array_equal(got_s1, want_s1)

    got_s2 = render(src, spec_s2, cache=cache)
    assert counts == {"prepare": 1, "quantise": 2}
    assert cache.prepare_hits == 1
    assert np.array_equal(got_s2, want_s2)


def test_freeze_distinguishes_types_and_normalises_edge_values() -> None:
    """_freeze separates bool/int, normalises NaN and -0.0, sorts dicts and fingerprints arrays."""
    assert _freeze(True) != _freeze(1)
    assert _freeze(False) != _freeze(0)
    assert _freeze(1) != _freeze(1.0)

    nan_a, nan_b = _freeze(float("nan")), _freeze(float("nan"))
    assert nan_a == nan_b
    assert hash(nan_a) == hash(nan_b)

    assert _freeze(-0.0) == _freeze(0.0)
    assert hash(_freeze(-0.0)) == hash(_freeze(0.0))

    dict_a = {"b": [1, {"y": 2, "x": 3}], "a": True}
    dict_b = {"a": True, "b": [1, {"x": 3, "y": 2}]}
    assert _freeze(dict_a) == _freeze(dict_b)
    assert hash(_freeze(dict_a)) == hash(_freeze(dict_b))

    arr_a = np.array([[1.0, 2.0]], dtype=np.float32)
    arr_b = np.array([[1.0, 2.0]], dtype=np.float32)
    arr_c = np.array([[1.0, 3.0]], dtype=np.float32)
    arr_f64 = np.array([[1.0, 2.0]], dtype=np.float64)
    assert _freeze(arr_a) == _freeze(arr_b)
    assert _freeze(arr_a) != _freeze(arr_c)
    assert _freeze(arr_a) != _freeze(arr_f64)


def test_lru_eviction_and_clear(monkeypatch: pytest.MonkeyPatch) -> None:
    """PipelineCache evicts the least recently used entries and clear() resets state."""
    with pytest.raises(ValueError):
        PipelineCache(max_entries=0)
    with pytest.raises(ValueError):
        PipelineCache(max_bytes=0)

    counts = _count_stages(monkeypatch)
    src = _image(16, 16)
    cache = PipelineCache(max_entries=2)

    spec_a = _spec(brightness=0.0)
    spec_b = _spec(brightness=0.1)
    spec_c = _spec(brightness=0.2)

    render(src, spec_a, cache=cache)
    render(src, spec_b, cache=cache)
    assert cache.prepare_size == 2
    assert cache.quantise_size == 2
    assert counts["prepare"] == 2

    # Touch A via a Level 2 hit so B becomes least recently used
    render(src, _spec(brightness=0.0, post_effects=[EffectInstance("test_invert")]), cache=cache)
    assert cache.quantise_hits == 1
    assert counts["prepare"] == 2

    # Insert C -> evicts B from both stages, keeps A
    render(src, spec_c, cache=cache)
    assert cache.prepare_size == 2
    assert cache.quantise_size == 2
    assert counts["prepare"] == 3

    # A should still be a Level 2 hit
    render(src, spec_a, cache=cache)
    assert counts["prepare"] == 3
    assert counts["quantise"] == 3
    assert cache.quantise_hits == 2

    # B was evicted -> must miss both stages
    render(src, spec_b, cache=cache)
    assert counts["prepare"] == 4
    assert counts["quantise"] == 4

    cache.clear()
    assert len(cache) == 0
    assert cache.bytes_used == 0
    assert cache.hits == 0
    assert cache.misses == 0
    render(src, spec_b, cache=cache)
    assert counts["prepare"] == 5
    assert cache.misses == 2


def test_max_bytes_eviction_and_oversized_entry_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    """max_bytes caps total cached memory across both stages and skips oversized entries."""
    src = _image(16, 16)
    frame_bytes = src.nbytes  # 16 * 16 * 3 * 4 = 3072 bytes

    # Budget fits exactly 2 float32 buffers total (1 prepare + 1 quantise)
    cache = PipelineCache(max_entries=16, max_bytes=2 * frame_bytes)
    assert cache.max_bytes == 2 * frame_bytes
    assert cache.bytes_used == 0

    spec_a = _spec(brightness=0.0)
    spec_b = _spec(brightness=0.2)
    want_a = render(src, spec_a)
    want_b = render(src, spec_b)

    counts = _count_stages(monkeypatch)
    assert np.array_equal(render(src, spec_a, cache=cache), want_a)
    assert cache.bytes_used == 2 * frame_bytes
    assert len(cache) == 2

    # Rendering spec_b must evict spec_a's entries to stay within max_bytes
    assert np.array_equal(render(src, spec_b, cache=cache), want_b)
    assert cache.bytes_used <= 2 * frame_bytes
    assert cache.bytes_used == 2 * frame_bytes
    assert len(cache) == 2

    # spec_b is still hot on Level 2
    render(src, _spec(brightness=0.2, post_effects=[EffectInstance("test_invert")]), cache=cache)
    assert counts == {"prepare": 2, "quantise": 2}
    assert cache.quantise_hits == 1

    # spec_a was evicted by max_bytes -> recomputes both stages
    render(src, spec_a, cache=cache)
    assert counts == {"prepare": 3, "quantise": 3}

    # An entry larger than max_bytes is skipped cleanly without error
    tiny = PipelineCache(max_entries=8, max_bytes=frame_bytes - 1)
    got = render(src, spec_a, cache=tiny)
    assert np.array_equal(got, want_a)
    assert tiny.bytes_used == 0
    assert len(tiny) == 0


def test_continuous_mode_caches_level1_and_skips_quantise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Continuous mode caches steps 1 to 5 and skips _quantise altogether."""
    src = _image(20, 16)
    base = PipelineSpec(algorithm_id=None, palette=None, brightness=0.1)
    post = PipelineSpec(
        algorithm_id=None,
        palette=None,
        brightness=0.1,
        post_effects=[EffectInstance("test_invert")],
    )
    expected0 = render(src, base)
    expected1 = render(src, post)

    counts = _count_stages(monkeypatch)
    cache = PipelineCache()

    out0 = render(src, base, cache=cache)
    assert counts == {"prepare": 1, "quantise": 0}
    assert cache.prepare_misses == 1
    assert cache.quantise_size == 0
    assert np.array_equal(out0, expected0)

    out1 = render(src, post, cache=cache)
    assert counts == {"prepare": 1, "quantise": 0}
    assert cache.prepare_hits == 1
    assert np.array_equal(out1, expected1)


def test_validation_errors_match_uncached_path() -> None:
    """Half-null specs, bad shapes, bad renderers and bad styles raise the exact same errors."""
    cache = PipelineCache()
    with pytest.raises(ValueError, match="continuous mode"):
        render(_image(), PipelineSpec(algorithm_id=None, palette=BW), cache=cache)
    with pytest.raises(ValueError, match="max_side"):
        render(_image(), _spec(), max_side=0, cache=cache)
    with pytest.raises(ValueError, match="expected an"):
        render(np.zeros((4, 4), dtype=np.float32), _spec(), cache=cache)
    with pytest.raises(KeyError, match="nope"):
        render(_image(), _spec(renderer="nope"), cache=cache)
    with pytest.raises(ValueError, match="render style"):
        render(_image(), _spec(renderer_style={"x": object()}), cache=cache)


def test_cache_is_thread_safe_under_concurrent_eviction() -> None:
    """Concurrent threads sharing a tight cache (max_entries=2) stay exact and consistent."""
    src = _image(24, 24)
    cache = PipelineCache(max_entries=2)
    specs = [
        _spec(brightness=0.0, post_effects=[EffectInstance("test_invert")]),
        _spec(brightness=0.0, post_effects=[EffectInstance("test_gain", {"gain": 0.5})]),
        _spec(brightness=0.1, algorithm_id="test_threshold", algorithm_params={"level": 0.4}),
        _spec(brightness=0.2, algorithm_id="test_threshold", algorithm_params={"level": 0.6}),
        _spec(brightness=-0.1, pixel_size=2),
        PipelineSpec(algorithm_id=None, palette=None, brightness=0.05),
    ]
    expected = [render(src, spec) for spec in specs]

    def run(idx: int) -> tuple[int, np.ndarray]:
        spec_idx = idx % len(specs)
        return spec_idx, render(src, specs[spec_idx], cache=cache)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(run, range(48)))

    for spec_idx, output in results:
        assert np.array_equal(output, expected[spec_idx])
    assert cache.prepare_size <= 2
    assert cache.quantise_size <= 2
    actual_bytes = sum(e.nbytes for e in cache._prepare.values()) + sum(
        e.nbytes for e in cache._quantise.values()
    )
    assert cache.bytes_used == actual_bytes


def test_worker_uses_pipeline_cache_across_large_source_stages_and_clears(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RenderWorker caches distinct 256 and 1024 stages on a >1024 px source and clears cleanly."""
    source = _image(900, 1200, seed=1)
    spec1 = _spec(pixel_size=2)
    spec2 = _spec(pixel_size=2, post_effects=[EffectInstance("test_invert")])
    spec3 = _spec(algorithm_id="test_threshold", algorithm_params={"level": 0.4}, pixel_size=2)

    expected2_coarse = render(source, spec2, max_side=PREVIEW_STAGES[0])
    expected2_fine = render(source, spec2, max_side=PREVIEW_STAGES[-1])
    expected3_fine = render(source, spec3, max_side=PREVIEW_STAGES[-1])

    counts = _count_stages(monkeypatch)
    worker = RenderWorker()
    assert worker.cache().max_entries == PREVIEW_CACHE_ENTRIES == 8
    assert worker.cache().max_bytes == PREVIEW_CACHE_MAX_BYTES == 128 * 1024 * 1024

    results: list[PreviewResult] = []
    worker.preview_ready.connect(results.append)
    worker.set_source(source)

    worker.request_preview(spec1)
    worker._render_preview()
    assert [res.max_side for res in results] == list(PREVIEW_STAGES)
    assert results[0].image.shape != results[-1].image.shape
    stages = len(PREVIEW_STAGES)
    assert counts == {"prepare": stages, "quantise": stages}
    assert worker.cache().prepare_size == stages
    assert worker.cache().quantise_size == stages
    assert worker.cache().bytes_used > 0

    # Changing only post_effects hits Level 2 for both 256 and 1024 stages
    results.clear()
    worker.request_preview(spec2)
    worker._render_preview()
    assert counts == {"prepare": stages, "quantise": stages}
    assert worker.cache().quantise_hits == stages
    assert np.array_equal(results[0].image, expected2_coarse)
    assert np.array_equal(results[-1].image, expected2_fine)

    # Changing algorithm_id hits Level 1 and recomputes only Level 2 for both stages
    results.clear()
    worker.request_preview(spec3)
    worker._render_preview()
    assert counts == {"prepare": stages, "quantise": 2 * stages}
    assert worker.cache().prepare_hits == stages
    assert np.array_equal(results[-1].image, expected3_fine)

    # Refusing an oversized source preserves the cache
    worker.set_source(np.zeros((9000, 16, 3), dtype=np.float32))
    assert len(worker.cache()) > 0
    assert worker.cache().bytes_used > 0

    # Loading a valid new source clears the cache and resets byte accounting
    worker.set_source(_image(48, 64, seed=2))
    assert len(worker.cache()) == 0
    assert worker.cache().bytes_used == 0
    assert worker.cache().hits == 0
    assert worker.cache().misses == 0


def test_prepare_key_and_hits_depend_on_px_scale() -> None:
    """Two previews of the same pixels at different px_scale never share a cache entry."""
    from lattice.cache import prepare_key

    spec = PipelineSpec(algorithm_id=None, palette=None, pre_blur=3.0)
    src = np.random.default_rng(3).random((24, 24, 3), dtype=np.float32)
    assert prepare_key(src, spec, None, 1.0) != prepare_key(src, spec, None, 0.5)
    assert prepare_key(src, spec, None) == prepare_key(src, spec, None, 1.0)
    cache = PipelineCache()
    full = render(src, spec, cache=cache)
    half = render(src, spec, cache=cache, px_scale=0.5)
    assert not np.array_equal(full, half)
    assert np.array_equal(half, render(src, spec, px_scale=0.5))
    assert np.array_equal(half, render(src, spec, cache=cache, px_scale=0.5))
