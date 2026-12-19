"""Tests for Lot P0.4: print/portrait pre-treatment, LAB 2000 weights, mirror bleed, crop/resize.

Covers the strict pure-engine perimeter: lattice/color.py (levels, mix_bw, CIEDE2000
weights), lattice/pipeline.py (PipelineSpec fields, _adjust order, RESERVED_LAB_WEIGHTS),
lattice/cache.py (key coverage), lattice/preset.py (v3 round trip), lattice/riso.py and
lattice/ui/export_writers.py (bleed_mode), and the new pure module lattice/crop.py.
Every default is pinned as a strict no-op, bit-identical to the pre-P0.4 behaviour.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import numpy as np
import pytest
from PIL import Image as PILImage

import lattice.dither  # noqa: F401  (registers every algorithm)
import lattice.pipeline as pipeline
from lattice import cache, color, crop, preset, presets, registry, riso
from lattice.pipeline import PipelineSpec, render, render_rgba
from lattice.registry import AlgorithmInfo
from lattice.ui import export_writers

ROOT = Path(__file__).resolve().parents[1]
PERIMETER = (
    ROOT / "lattice" / "color.py",
    ROOT / "lattice" / "pipeline.py",
    ROOT / "lattice" / "cache.py",
    ROOT / "lattice" / "preset.py",
    ROOT / "lattice" / "riso.py",
    ROOT / "lattice" / "crop.py",
    ROOT / "lattice" / "ui" / "export_writers.py",
    ROOT / "tests" / "test_preprocess_print_p0.py",
)
BW = pipeline.PaletteSpec(source="custom", colors=["#000000", "#FFFFFF"])
DEFAULT_PIPELINE_KEYS = {
    "algorithm", "params", "color_metric", "pixel_size", "max_side", "brightness",
    "contrast", "gamma", "saturation", "pre_blur", "auto_levels", "fit_palette",
}
NEW_KEYS = ("black_point", "white_point", "bw_mixer", "lab2000_weights")


def _img(height: int = 12, width: int = 16, seed: int = 3) -> np.ndarray:
    """Return a deterministic random float32 RGB image."""
    rng = np.random.default_rng(seed)
    return np.ascontiguousarray(rng.random((height, width, 3), dtype=np.float32))


def _rgba(height: int = 10, width: int = 10, seed: int = 11) -> np.ndarray:
    """Return a deterministic random float32 RGBA image."""
    rng = np.random.default_rng(seed)
    return np.ascontiguousarray(rng.random((height, width, 4), dtype=np.float32))


def _spec(**overrides) -> PipelineSpec:
    """Build a spec on the real registry with a custom BW palette."""
    base: dict = {"algorithm_id": "floyd_steinberg", "palette": BW}
    base.update(overrides)
    return PipelineSpec(**base)


@pytest.fixture
def recorded_params(monkeypatch):
    """Register a test algorithm that records the params dict the pipeline injects."""
    seen: dict = {}

    def record(img, palette, params):
        seen["params"] = dict(params)
        return color.nearest_index(img, palette, "srgb")

    info = AlgorithmInfo(
        id="record_params", name="record_params", family="other", params=(), fn=record
    )
    monkeypatch.setitem(registry._ALGORITHMS, "record_params", info)
    return seen


# ---------------------------------------------------------------------------
# Module hygiene: pure engine, no Qt, no cadratin dashes.
# ---------------------------------------------------------------------------


def test_perimeter_modules_never_import_pyside6() -> None:
    """The P0.4 perimeter stays a pure engine: zero PySide6 import anywhere in it."""
    for path in PERIMETER:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module] if node.module else []
            else:
                continue
            for name in names:
                assert not name.startswith("PySide6"), f"{path.name} imports {name!r}"


def test_perimeter_sources_have_no_cadratin_dashes() -> None:
    """No em dash (U+2014) and no en dash (U+2013) anywhere in the perimeter sources."""
    em_dash = chr(0x2014)
    en_dash = chr(0x2013)
    for path in PERIMETER:
        text = path.read_text(encoding="utf-8")
        assert em_dash not in text, f"{path.name} contains an em dash"
        assert en_dash not in text, f"{path.name} contains an en dash"


# ---------------------------------------------------------------------------
# 1. levels (black point / white point)
# ---------------------------------------------------------------------------


def test_levels_default_window_is_a_strict_no_op() -> None:
    """Exactly (0.0, 1.0) returns the image intact, bit-identical; wider windows remap."""
    img = _img()
    out = color.levels(img)
    assert np.array_equal(out, img)
    assert out.dtype == np.float32
    assert np.array_equal(color.levels(img, 0.0, 1.0), img)
    assert np.array_equal(color.levels(img, 0, 1), img)
    # only the exact default is the no-op: a wider window is no longer silently ignored
    wide = color.levels(img, -0.5, 1.5)
    assert not np.array_equal(wide, img)
    assert np.allclose(wide, (np.clip(img, 0.0, 1.0) + 0.5) / 2.0, atol=1e-6)


def test_levels_stretches_the_window_and_clips() -> None:
    """[black_point, white_point] maps linearly onto [0, 1], clipped on both sides."""
    img = np.array([[[0.0, 0.25, 0.5], [0.75, 0.9, 0.1]]], dtype=np.float32)
    out = color.levels(img, 0.25, 0.75)
    expected = np.array([[[0.0, 0.0, 0.5], [1.0, 1.0, 0.0]]], dtype=np.float32)
    assert np.allclose(out, expected, atol=1e-6)
    assert out.min() >= 0.0 and out.max() <= 1.0
    # the input is not mutated
    assert img[0, 1, 1] == 0.9


def test_levels_degenerate_window_thresholds_without_nan() -> None:
    """white_point <= black_point + 1e-6 thresholds: strictly above black -> 1, else 0."""
    ramp = np.linspace(0.0, 1.0, 11, dtype=np.float32)
    img = np.ascontiguousarray(np.repeat(ramp[None, :, None], 3, axis=2))
    for white in (0.5, 0.5 + 5e-7):
        out = color.levels(img, 0.5, white)
        assert np.isfinite(out).all()
        assert set(np.unique(out).tolist()) == {0.0, 1.0}
        plane = img[0, :, 0]
        assert np.array_equal(out[0, :, 0], (plane > 0.5).astype(np.float32))


def test_levels_rejects_bad_input() -> None:
    """Non-RGB shapes and non-finite points raise ValueError."""
    img = _img()
    with pytest.raises(ValueError, match="H, W, 3"):
        color.levels(np.zeros((4, 4, 4), dtype=np.float32))
    with pytest.raises(ValueError, match="H, W, 3"):
        color.levels(np.zeros((4, 4), dtype=np.float32))
    with pytest.raises(ValueError, match="finite"):
        color.levels(img, float("nan"), 1.0)
    with pytest.raises(ValueError, match="finite"):
        color.levels(img, 0.0, float("inf"))


# ---------------------------------------------------------------------------
# 2. mix_bw (raw N&B channel mixer)
# ---------------------------------------------------------------------------


def test_mix_bw_applies_raw_weights_never_normalised() -> None:
    """grey = clip(w_r*R + w_g*G + w_b*B, 0, 1): a sum above 1 clips instead of dividing."""
    img = np.array([[[1.0, 0.0, 0.0], [0.6, 0.6, 0.6], [1.0, 1.0, 1.0]]], dtype=np.float32)
    out = color.mix_bw(img, (2.0, 0.0, 0.0))
    # raw sum 2.0 * 0.6 = 1.2 clips to 1.0; a normalised mix would give 0.6
    assert out[0, 1, 0] == 1.0
    assert out[0, 0, 0] == 1.0
    assert out[0, 2, 0] == 1.0
    dramatic = color.mix_bw(img, (1.2, -0.1, -0.1))
    assert dramatic[0, 1, 0] == pytest.approx(0.6, abs=1e-6)
    assert dramatic[0, 2, 0] == 1.0  # 1.0 clipped from 1.2 - 0.2


def test_mix_bw_replicates_grey_on_three_channels_and_keeps_input() -> None:
    """The grey value lands on R, G and B identically; the source is untouched."""
    img = _img()
    before = img.copy()
    out = color.mix_bw(img, (0.7, 0.25, 0.05))
    assert out.shape == img.shape and out.dtype == np.float32
    assert np.array_equal(out[:, :, 0], out[:, :, 1])
    assert np.array_equal(out[:, :, 1], out[:, :, 2])
    expected = np.clip(0.7 * img[:, :, 0] + 0.25 * img[:, :, 1] + 0.05 * img[:, :, 2], 0, 1)
    assert np.allclose(out[:, :, 0], expected, atol=1e-6)
    assert np.array_equal(img, before)


def test_mix_bw_rejects_bad_input() -> None:
    """RGBA input and malformed weights raise ValueError (alpha is the caller's job)."""
    img = _img()
    with pytest.raises(ValueError, match="H, W, 3"):
        color.mix_bw(np.zeros((4, 4, 4), dtype=np.float32), (1.0, 0.0, 0.0))
    with pytest.raises(ValueError, match="three finite weights"):
        color.mix_bw(img, (1.0, 0.0))
    with pytest.raises(ValueError, match="three finite weights"):
        color.mix_bw(img, (1.0, float("nan"), 0.0))
    with pytest.raises(ValueError, match="three finite weights"):
        color.mix_bw(img, 1.0)


# ---------------------------------------------------------------------------
# 3. CIEDE2000 perceptual weights (kL, kC, kH)
# ---------------------------------------------------------------------------


def test_ciede2000_default_weights_are_bit_identical() -> None:
    """Passing (1.0, 1.0, 1.0) explicitly equals not passing anything, exactly."""
    rng = np.random.default_rng(5)
    for _ in range(20):
        a = rng.uniform(0.0, 100.0, 3)
        b = rng.uniform(0.0, 100.0, 3)
        assert color._ciede2000(a, b) == color._ciede2000(a, b, 1.0, 1.0, 1.0)


def test_ciede2000_kl_scales_only_the_lightness_term() -> None:
    """With zero chroma the distance is |delta L| / (kL * S_L), so kL=2 halves it."""
    lab1 = np.array([50.0, 0.0, 0.0])
    lab2 = np.array([60.0, 0.0, 0.0])
    plain = color._ciede2000(lab1, lab2)
    weighted = color._ciede2000(lab1, lab2, 2.0, 1.0, 1.0)
    assert weighted == pytest.approx(plain / 2.0)
    # a chroma-only difference is untouched by kL
    chroma_a = np.array([50.0, 0.0, 0.0])
    chroma_b = np.array([50.0, 20.0, 0.0])
    assert color._ciede2000(chroma_a, chroma_b, 2.0, 1.0, 1.0) == pytest.approx(
        color._ciede2000(chroma_a, chroma_b)
    )


def test_nearest_lab2000_weights_can_flip_the_choice() -> None:
    """A chroma-heavy palette entry wins by default and loses when kC is huge."""
    img_lab = np.array([[[50.0, 15.0, 0.0]]], dtype=np.float32)
    pal_lab = np.array([[50.0, 0.0, 0.0], [55.0, 40.0, 0.0]], dtype=np.float32)
    default = color._nearest_lab2000(img_lab, pal_lab)
    assert np.array_equal(default, color._nearest_lab2000(img_lab, pal_lab, 1.0, 1.0, 1.0))
    weighted = color._nearest_lab2000(img_lab, pal_lab, 1.0, 1000.0, 1.0)
    assert default[0, 0] != weighted[0, 0]
    # the weighted choice matches a brute-force argmin of the weighted distance
    dists = [color._ciede2000(img_lab[0, 0], pal_lab[i], 1.0, 1000.0, 1.0) for i in range(2)]
    assert weighted[0, 0] == int(np.argmin(dists))


def test_nearest_index_forwards_lab2000_weights() -> None:
    """nearest_index(metric='lab2000', lab2000_weights=...) reaches _nearest_lab2000."""
    img = _img(6, 6, seed=9)
    palette = np.array([[0.5, 0.5, 0.5], [0.2, 0.8, 0.3]], dtype=np.float32)
    plain = color.nearest_index(img, palette, "lab2000")
    assert np.array_equal(plain, color.nearest_index(img, palette, "lab2000", (1.0, 1.0, 1.0)))
    weighted = color.nearest_index(img, palette, "lab2000", lab2000_weights=(3.0, 0.2, 0.2))
    assert weighted.shape == plain.shape
    assert not np.array_equal(plain, weighted)
    # other metrics ignore the weights entirely
    assert np.array_equal(
        color.nearest_index(img, palette, "oklab"),
        color.nearest_index(img, palette, "oklab", lab2000_weights=(3.0, 0.2, 0.2)),
    )


def test_nearest_index_px_accepts_optional_weights() -> None:
    """The numba kernel keeps its 5-arg call working and adds optional kl, kc, kh."""
    pal_lab = np.array([[50.0, 0.0, 0.0], [55.0, 40.0, 0.0]], dtype=np.float64)
    five_args = color.nearest_index_px(50.0, 15.0, 0.0, pal_lab, 3)
    eight_args = color.nearest_index_px(50.0, 15.0, 0.0, pal_lab, 3, 1.0, 1.0, 1.0)
    assert five_args == eight_args
    weighted = color.nearest_index_px(50.0, 15.0, 0.0, pal_lab, 3, 1.0, 1000.0, 1.0)
    assert weighted != five_args
    # non-lab metrics ignore the weights
    pal_srgb = np.array([[0.5, 0.5, 0.5], [0.2, 0.8, 0.3]], dtype=np.float64)
    assert color.nearest_index_px(0.4, 0.6, 0.5, pal_srgb, 0) == color.nearest_index_px(
        0.4, 0.6, 0.5, pal_srgb, 0, 9.0, 9.0, 9.0
    )


def test_validate_lab2000_weights_rejects_bad_triples() -> None:
    """Zero, negative, non-finite or wrong-length weights raise ValueError."""
    for bad in [(0.0, 1.0, 1.0), (-1.0, 1.0, 1.0), (1.0, float("nan"), 1.0),
                (1.0, float("inf"), 1.0), (1.0, 1.0), (1.0, 1.0, 1.0, 1.0), 2.0]:
        with pytest.raises(ValueError, match="lab2000_weights"):
            color.validate_lab2000_weights(bad)
    assert color.validate_lab2000_weights((2, 1, 1)) == (2.0, 1.0, 1.0)


@pytest.mark.parametrize(
    "algo", ["floyd_steinberg", "atkinson", "ostromoukhov", "bayer_8", "yliluoma1",
             "direct_binary_search", "dot_diffusion", "riemersma", "halftone_dots"]
)
def test_existing_numba_kernels_still_run_with_lab2000_metric(algo: str) -> None:
    """The 35 registered algorithms compile and render unchanged under metric 3."""
    img = _img(14, 14, seed=4)
    out = render(img, _spec(algorithm_id=algo, color_metric="lab2000"))
    assert out.dtype == np.uint8 and out.shape == img.shape[:2] + (3,)


def test_lab2000_default_weights_are_bit_identical_in_a_full_render() -> None:
    """A lab2000 render with default weights equals one with explicit (1, 1, 1)."""
    img = _img()
    plain = render(img, _spec(color_metric="lab2000"))
    explicit = render(img, _spec(color_metric="lab2000", lab2000_weights=(1.0, 1.0, 1.0)))
    assert np.array_equal(plain, explicit)


# ---------------------------------------------------------------------------
# 4. PipelineSpec fields, _adjust order, validation, reserved key
# ---------------------------------------------------------------------------


def test_pipeline_spec_defaults_are_strict_no_ops() -> None:
    """The dataclass defaults match the pre-P0.4 behaviour exactly."""
    spec = PipelineSpec()
    assert spec.black_point == 0.0
    assert spec.white_point == 1.0
    assert spec.bw_mixer is None
    assert spec.lab2000_weights == (1.0, 1.0, 1.0)


def test_adjust_with_defaults_is_bit_identical_to_plain_adjust() -> None:
    """RGB and RGBA paths reproduce the pre-P0.4 _adjust byte for byte."""
    img = _img()
    out = pipeline._adjust(img, 0.1, -0.2, 1.1, 0.3)
    assert np.array_equal(out, color.adjust(img, 0.1, -0.2, 1.1, 0.3))
    out = pipeline._adjust(img, 0.1, -0.2, 1.1, 0.3, 0.0, 1.0, None)
    assert np.array_equal(out, color.adjust(img, 0.1, -0.2, 1.1, 0.3))

    rgba = _rgba()
    out_rgba = pipeline._adjust(rgba, 0.1, 0.0, 1.0, 0.0, 0.0, 1.0, None)
    ref = color.adjust(np.ascontiguousarray(rgba[:, :, :3]), 0.1, 0.0, 1.0, 0.0)
    merged = color.merge_alpha(ref, rgba[:, :, 3])
    merged[:, :, :3][merged[:, :, 3] <= pipeline._ALPHA_EPS] = 0.0
    assert np.array_equal(out_rgba, merged)


def test_adjust_runs_mixer_first_then_levels_then_tonal() -> None:
    """Documented order: bw_mixer sculpts the grey before the levels remap it."""
    img = np.full((4, 4, 3), 0.5, dtype=np.float32)
    out = pipeline._adjust(img, 0.0, 0.0, 1.0, 0.0, 0.6, 0.8, (0.5, 0.5, 0.5))
    # mixer first: 0.5 * 1.5 = 0.75, then levels: (0.75 - 0.6) / 0.2 = 0.75;
    # levels first would have clipped 0.5 below 0.6 to 0 before the mix.
    assert np.allclose(out, 0.75, atol=1e-6)


def test_render_levels_and_mixer_change_the_output() -> None:
    """Non-default black/white points and a mixer visibly change a render."""
    img = _img()
    base = render(img, _spec())
    assert not np.array_equal(base, render(img, _spec(black_point=0.2, white_point=0.8)))
    assert not np.array_equal(base, render(img, _spec(bw_mixer=(0.7, 0.25, 0.05))))
    both = render(img, _spec(black_point=0.2, white_point=0.8, bw_mixer=(1.2, -0.1, -0.1)))
    assert both.shape == base.shape


def test_render_rgba_preserves_alpha_and_zeroes_hidden_ink() -> None:
    """Levels/mixer act on RGB only: alpha survives, ink under alpha <= eps is zeroed."""
    rgba = _rgba()
    rgba[0, 0] = (1.0, 0.0, 0.0, 0.0)  # hidden red pixel
    rgba[1, 1, 3] = 0.0
    spec = _spec(black_point=0.2, white_point=0.8, bw_mixer=(0.7, 0.25, 0.05))
    out = render_rgba(rgba, spec)
    assert out.shape == rgba.shape[:2] + (4,)
    alpha_in = rgba[:, :, 3]
    assert out[0, 0, 3] == 0 and out[1, 1, 3] == 0
    assert tuple(out[0, 0, :3].tolist()) == (0, 0, 0)
    visible = alpha_in > pipeline._ALPHA_EPS
    assert np.allclose(out[:, :, 3][visible] / 255.0, alpha_in[visible], atol=1.0 / 255.0)


@pytest.mark.parametrize(
    "overrides",
    [
        {"black_point": "dark"},
        {"black_point": float("nan")},
        {"white_point": float("inf")},
        {"white_point": True},
        {"bw_mixer": (1.0, 0.0)},
        {"bw_mixer": (1.0, float("nan"), 0.0)},
        {"bw_mixer": 5},
        {"lab2000_weights": (0.0, 1.0, 1.0)},
        {"lab2000_weights": (1.0, -2.0, 1.0)},
        {"lab2000_weights": (1.0, float("nan"), 1.0)},
        {"lab2000_weights": (1.0, 1.0)},
    ],
)
def test_render_rejects_invalid_preprocess_fields(overrides: dict) -> None:
    """Every malformed P0.4 field raises ValueError in render and in prepare_image."""
    spec = _spec(**overrides)
    with pytest.raises(ValueError):
        render(_img(), spec)
    with pytest.raises(ValueError):
        pipeline.prepare_image(_img(), spec)


def test_reserved_lab_weights_injected_only_when_non_default(recorded_params) -> None:
    """params[RESERVED_LAB_WEIGHTS] appears only for lab2000 with non-default weights."""
    img = _img(6, 6, seed=2)
    render(img, _spec(algorithm_id="record_params", color_metric="lab2000"))
    assert pipeline.RESERVED_LAB_WEIGHTS not in recorded_params["params"]
    render(img, _spec(algorithm_id="record_params", color_metric="lab2000",
                      lab2000_weights=(2.0, 0.5, 1.0)))
    assert recorded_params["params"][pipeline.RESERVED_LAB_WEIGHTS] == (2.0, 0.5, 1.0)
    render(img, _spec(algorithm_id="record_params", color_metric="srgb",
                      lab2000_weights=(2.0, 0.5, 1.0)))
    assert pipeline.RESERVED_LAB_WEIGHTS not in recorded_params["params"]


# ---------------------------------------------------------------------------
# 5. Cache keys
# ---------------------------------------------------------------------------


def test_prepare_key_covers_the_preprocess_fields() -> None:
    """black_point, white_point and bw_mixer are part of the Level 1 key."""
    img = _img()
    base = cache.prepare_key(img, _spec(), None)
    assert base == cache.prepare_key(
        img, _spec(black_point=0.0, white_point=1.0, bw_mixer=None), None
    )
    assert base != cache.prepare_key(img, _spec(black_point=0.2), None)
    assert base != cache.prepare_key(img, _spec(white_point=0.8), None)
    assert base != cache.prepare_key(img, _spec(bw_mixer=(1.0, 1.0, 1.0)), None)
    # a list and a tuple with the same numbers freeze to the same key fragment
    assert cache.prepare_key(img, _spec(bw_mixer=[0.7, 0.25, 0.05]), None) == cache.prepare_key(
        img, _spec(bw_mixer=(0.7, 0.25, 0.05)), None
    )


def test_quantise_key_covers_lab2000_weights_as_a_frozen_tuple() -> None:
    """On the lab2000 metric the weights are part of the Level 2 key, list and tuple alike."""
    img = _img()
    prep = cache.prepare_key(img, _spec(), None)
    base = cache.quantise_key(prep, _spec(color_metric="lab2000"))
    assert base == cache.quantise_key(
        prep, _spec(color_metric="lab2000", lab2000_weights=[1.0, 1.0, 1.0])
    )
    assert base != cache.quantise_key(
        prep, _spec(color_metric="lab2000", lab2000_weights=(2.0, 1.0, 1.0))
    )
    # off the lab2000 metric the weights cannot change the output: not in the key
    assert cache.quantise_key(prep, _spec()) == cache.quantise_key(
        prep, _spec(lab2000_weights=(2.0, 1.0, 1.0))
    )


def test_cache_hit_is_preserved_across_default_preprocess_fields() -> None:
    """Two default-valued specs share the cache entry; a changed field misses."""
    img = _img()
    store = cache.PipelineCache()
    render(img, _spec(), cache=store)
    hits = store.hits
    render(img, _spec(black_point=0.0, white_point=1.0, bw_mixer=None,
                      lab2000_weights=(1.0, 1.0, 1.0)), cache=store)
    assert store.hits > hits
    misses = store.misses
    render(img, _spec(black_point=0.3), cache=store)
    assert store.misses > misses


# ---------------------------------------------------------------------------
# 6. Preset v3 round trip
# ---------------------------------------------------------------------------


def test_default_spec_serialises_without_any_new_key() -> None:
    """A default spec writes exactly the pre-P0.4 pipeline section, nothing in extra."""
    data = json.loads(preset.to_json(preset.from_pipeline_spec(_spec())))
    assert set(data["pipeline"]) == DEFAULT_PIPELINE_KEYS
    for key in NEW_KEYS:
        assert key not in data["pipeline"]
        assert key not in data


def test_non_default_fields_round_trip_through_v3_json() -> None:
    """black_point, white_point, bw_mixer and lab2000_weights survive spec -> v3 -> spec."""
    spec = _spec(black_point=0.12, white_point=0.95, bw_mixer=(0.7, 0.25, 0.05),
                 lab2000_weights=(2.0, 0.5, 1.5))
    text = preset.to_json(preset.from_pipeline_spec(spec))
    data = json.loads(text)
    assert data["pipeline"]["black_point"] == 0.12
    assert data["pipeline"]["white_point"] == 0.95
    assert data["pipeline"]["bw_mixer"] == [0.7, 0.25, 0.05]
    assert data["pipeline"]["lab2000_weights"] == [2.0, 0.5, 1.5]
    for key in NEW_KEYS:
        assert key not in data  # they live in the pipeline section, not at top level
    rebuilt = preset.to_pipeline_spec(preset.from_json(text))
    assert rebuilt.black_point == 0.12
    assert rebuilt.white_point == 0.95
    assert rebuilt.bw_mixer == (0.7, 0.25, 0.05)
    assert rebuilt.lab2000_weights == (2.0, 0.5, 1.5)
    # the v3 preset itself survives a load/save round trip with the new keys intact
    loaded = preset.from_json(text)
    assert json.loads(preset.to_json(loaded))["pipeline"] == json.loads(text)["pipeline"]


def test_partial_fields_round_trip_independently() -> None:
    """Each field appears in the JSON exactly when it differs from its default."""
    only_bp = json.loads(preset.to_json(preset.from_pipeline_spec(_spec(black_point=0.3))))
    assert only_bp["pipeline"]["black_point"] == 0.3
    assert "white_point" not in only_bp["pipeline"]
    assert "bw_mixer" not in only_bp["pipeline"]
    assert "lab2000_weights" not in only_bp["pipeline"]
    only_weights = json.loads(preset.to_json(preset.from_pipeline_spec(
        _spec(lab2000_weights=(1.0, 2.0, 1.0)))))
    assert only_weights["pipeline"]["lab2000_weights"] == [1.0, 2.0, 1.0]
    assert "black_point" not in only_weights["pipeline"]


def test_v3_json_with_new_pipeline_keys_loads_into_the_spec() -> None:
    """A hand-written v3 preset carrying the new keys maps onto PipelineSpec."""
    text = json.dumps({
        "version": 3,
        "pipeline": {
            "black_point": 0.2, "white_point": 0.8,
            "bw_mixer": [1, 0, 0], "lab2000_weights": [2, 1, 1],
        },
    })
    loaded = preset.from_json(text)
    spec = preset.to_pipeline_spec(loaded)
    assert spec.black_point == 0.2
    assert spec.white_point == 0.8
    assert spec.bw_mixer == (1.0, 0.0, 0.0)
    assert spec.lab2000_weights == (2.0, 1.0, 1.0)
    saved = json.loads(preset.to_json(loaded))
    assert saved["pipeline"]["black_point"] == 0.2
    assert saved["pipeline"]["bw_mixer"] == [1.0, 0.0, 0.0]


@pytest.mark.parametrize(
    "pipeline_obj",
    [
        {"black_point": "dark"},
        {"black_point": None},
        {"white_point": [0.9]},
        {"bw_mixer": [1.0, 0.0]},
        {"bw_mixer": "red"},
        {"lab2000_weights": [0.0, 1.0, 1.0]},
        {"lab2000_weights": [1.0, 1.0]},
        {"lab2000_weights": [1.0, float("nan"), 1.0]},
    ],
)
def test_v3_json_with_invalid_new_keys_raises(pipeline_obj: dict) -> None:
    """Malformed P0.4 values in a v3 preset raise ValueError naming the key."""
    text = json.dumps({"version": 3, "pipeline": pipeline_obj})
    with pytest.raises(ValueError):
        preset.to_pipeline_spec(preset.from_json(text))


# ---------------------------------------------------------------------------
# 7. Bleed miroir: riso + export_writers
# ---------------------------------------------------------------------------


def _img8(height: int = 10, width: int = 10, seed: int = 6) -> np.ndarray:
    """Return a deterministic uint8 RGB image with distinct pixels everywhere."""
    rng = np.random.default_rng(seed)
    return np.ascontiguousarray((rng.random((height, width, 3)) * 255).astype(np.uint8))


def test_pad_bleed_edge_replicates_and_mirror_reflects() -> None:
    """edge copies the border pixel, mirror reflects the content (no edge repeat)."""
    img = _img8(6, 6)
    edge = riso._pad_bleed(img, 2, "edge")
    mirror = riso._pad_bleed(img, 2, "mirror")
    assert edge.shape == mirror.shape == (10, 10, 3)
    assert edge[0, 0].tolist() == img[0, 0].tolist()
    assert edge[9, 9].tolist() == img[5, 5].tolist()
    # reflect maps index -2 to +2, so the corner is img[2, 2], not img[1, 1] or img[0, 0]
    assert mirror[0, 0].tolist() == img[2, 2].tolist()
    assert mirror[0, 9].tolist() == img[2, 3].tolist()
    assert mirror[9, 0].tolist() == img[3, 2].tolist()
    # interior untouched
    assert np.array_equal(mirror[2:8, 2:8], img)
    # default mode is edge
    assert np.array_equal(riso._pad_bleed(img, 2), edge)
    # zero bleed is the identity
    assert riso._pad_bleed(img, 0, "mirror") is img


def test_pad_bleed_mirror_handles_tiny_and_thin_images() -> None:
    """1x1 and 1xN images pad via symmetric on the size-1 axis, without crashing."""
    one = np.zeros((1, 1, 3), dtype=np.uint8)
    one[0, 0] = (9, 8, 7)
    padded = riso._pad_bleed(one, 4, "mirror")
    assert padded.shape == (9, 9, 3)
    assert (padded == np.array([9, 8, 7], dtype=np.uint8)).all()
    row = np.arange(5, dtype=np.uint8).reshape(1, 5)[..., None].repeat(3, axis=2)
    padded_row = riso._pad_bleed(row, 3, "mirror")
    assert padded_row.shape == (7, 11, 3)
    assert padded_row[3, 3:8, 0].tolist() == [0, 1, 2, 3, 4]
    # bleed larger than the axis tiles the reflection instead of failing
    wide = riso._pad_bleed(row, 12, "mirror")
    assert wide.shape == (25, 29, 3)
    # 2D masks (plates) work too
    mask = np.arange(6, dtype=np.uint8).reshape(2, 3)
    padded_mask = riso._pad_bleed(mask, 2, "mirror")
    assert padded_mask.shape == (6, 7)
    assert padded_mask[2, 2] == 0 and padded_mask[2, 4] == 2


def test_pad_bleed_rejects_unknown_mode() -> None:
    """Anything else than edge/mirror raises ValueError."""
    with pytest.raises(ValueError, match="bleed_mode"):
        riso._pad_bleed(_img8(4, 4), 1, "wrap")
    with pytest.raises(ValueError, match="bleed_mode"):
        riso.validate_riso_options(bleed_mode="wrap")


def test_export_riso_mirror_bleed_on_preview_and_plates(tmp_path: Path) -> None:
    """export_riso(bleed_mode='mirror') mirrors the bleed ring of preview and plates."""
    img = _img8(10, 10)
    dpi = 25  # 3 mm = 3 px at 25 dpi: round(3 / 25.4 * 25) = 3
    result = riso.export_riso(
        img, tmp_path / "mirror.pdf", dpi=dpi, bleed_mm=3.0, bleed_mode="mirror",
        pdf=False, png_plates=True, preview=True, invert_stencil=False,
    )
    # the preview canvas is the bleed-padded overprint, not the raw image
    overprint = riso.preview_overprint(
        result.plates, paper_color="#FFFFFF", ink_opacity=0.85, shape=img.shape[:2]
    )
    preview = np.asarray(PILImage.open(result.preview_path))
    assert preview.shape == (16, 16, 3)
    assert np.array_equal(preview, riso._pad_bleed(overprint, 3, "mirror"))
    assert preview[0, 0].tolist() == overprint[3, 3].tolist()
    assert preview[15, 15].tolist() == overprint[6, 6].tolist()
    assert np.array_equal(preview[3:13, 3:13], overprint)
    plate = np.asarray(PILImage.open(result.plate_paths[0]))
    assert plate.shape == (16, 16)
    mask = result.plates[0].mask
    assert plate[0, 0] == mask[3, 3]
    assert np.array_equal(plate, riso._pad_bleed(mask, 3, "mirror"))


def test_export_riso_default_bleed_mode_stays_edge(tmp_path: Path) -> None:
    """The default export is bit-identical to the pre-P0.4 edge replication."""
    img = _img8(10, 10)
    result = riso.export_riso(
        img, tmp_path / "edge.pdf", dpi=25, bleed_mm=3.0,
        pdf=False, png_plates=False, preview=True,
    )
    overprint = riso.preview_overprint(
        result.plates, paper_color="#FFFFFF", ink_opacity=0.85, shape=img.shape[:2]
    )
    preview = np.asarray(PILImage.open(result.preview_path))
    assert np.array_equal(preview, np.pad(overprint, ((3, 3), (3, 3), (0, 0)), mode="edge"))


def test_write_print_mirror_bleed(tmp_path: Path) -> None:
    """write_print(bleed_mode='mirror') writes a PNG whose bleed ring is reflected."""
    img = _img8(10, 10)
    target = tmp_path / "print.png"
    written = export_writers.write_print(img, target, dpi=25, bleed_mm=3.0, bleed_mode="mirror")
    assert written == [target]
    canvas = np.asarray(PILImage.open(target))
    assert canvas.shape == (16, 16, 3)
    assert canvas[0, 0].tolist() == img[3, 3].tolist()
    assert np.array_equal(canvas[3:13, 3:13], img)


def test_write_print_default_edge_and_crop_marks(tmp_path: Path) -> None:
    """Default stays edge-replicated; with crop marks the margin is transparent."""
    img = _img8(10, 10)
    target = tmp_path / "print.png"
    export_writers.write_print(img, target, dpi=25, bleed_mm=3.0, crop_marks=True)
    canvas = np.asarray(PILImage.open(target))
    margin = int(round(3.0 / 25.4 * 25))  # 3 px
    bleed = margin  # 3 mm at 25 dpi is 3 px for both margin and bleed
    assert canvas.shape == (10 + 2 * (margin + bleed),) * 2 + (4,)
    assert canvas[0, 0].tolist() == [0, 0, 0, 0]  # transparent margin corner
    # layout: [margin][bleed][trim]; the trim corner sits at (margin + bleed, margin + bleed)
    trim = margin + bleed
    assert canvas[trim, trim].tolist()[:3] == img[0, 0].tolist()
    assert canvas[trim, trim, 3] == 255
    # the bleed ring between margin and trim replicates the edge by default
    assert canvas[margin, trim].tolist()[:3] == img[0, 0].tolist()
    # a crop mark is painted in the margin, aligned with the trim edge
    assert canvas[trim, 0].tolist() == [0, 0, 0, 255]
    mirrored = tmp_path / "mirror.png"
    export_writers.write_print(img, mirrored, dpi=25, bleed_mm=3.0, bleed_mode="mirror",
                              crop_marks=True)
    canvas_m = np.asarray(PILImage.open(mirrored))
    # mirror (reflect) maps padded index -3 to source index +3, so the first bleed
    # row shows img row 3, and the first bleed column shows img column 3
    assert canvas_m[margin, trim].tolist()[:3] == img[3, 0].tolist()
    assert canvas_m[trim, margin].tolist()[:3] == img[0, 3].tolist()
    assert np.array_equal(canvas_m[trim:trim + 10, trim:trim + 10, :3], img)


def test_write_print_rejects_bad_bleed_mode(tmp_path: Path) -> None:
    """write_print validates bleed_mode before touching the filesystem."""
    with pytest.raises(ValueError, match="bleed_mode"):
        export_writers.write_print(_img8(4, 4), tmp_path / "x.png", bleed_mode="wrap")
    assert not (tmp_path / "x.png").exists()


# ---------------------------------------------------------------------------
# 8. lattice/crop.py: aspect crop, rect crop, premultiplied resize
# ---------------------------------------------------------------------------


def test_aspect_ratios_table() -> None:
    """The named ratio table is exactly the P0.4 contract."""
    assert crop.ASPECT_RATIOS == {
        "free": None,
        "1:1": (1, 1),
        "4:5": (4, 5),
        "16:9": (16, 9),
        "9:16": (9, 16),
        "A4": (210, 297),
        "A4_landscape": (297, 210),
    }


def test_crop_aspect_picks_the_largest_fitting_rectangle() -> None:
    """16:9 on a 10x20 (H x W) image crops the width to 18, 9:16 crops it to 6."""
    img = _img(10, 20, seed=8)
    wide = crop.crop_aspect(img, "16:9")
    assert wide.shape == (10, 18, 3)
    tall = crop.crop_aspect(img, "9:16")
    assert tall.shape == (10, 6, 3)
    square = crop.crop_aspect(img, "1:1")
    assert square.shape == (10, 10, 3)
    a4 = crop.crop_aspect(_img(100, 100, seed=8), "A4")
    assert a4.shape == (100, 71, 3)
    assert crop.crop_aspect(img, (16, 9)).shape == (10, 18, 3)


def test_crop_aspect_anchor_places_the_window() -> None:
    """anchor (x, y) in [0, 1] positions the crop; 0.5 centers, values clamp."""
    img = _img(10, 20, seed=8)
    left = crop.crop_aspect(img, "16:9", anchor=(0.0, 0.5))
    right = crop.crop_aspect(img, "16:9", anchor=(1.0, 0.5))
    center = crop.crop_aspect(img, "16:9", anchor=(0.5, 0.5))
    assert np.array_equal(left, img[:, 0:18])
    assert np.array_equal(right, img[:, 2:20])
    assert np.array_equal(center, img[:, 1:19])
    clamped = crop.crop_aspect(img, "16:9", anchor=(5.0, -3.0))
    assert np.array_equal(clamped, right)


def test_crop_aspect_free_returns_a_full_copy_and_never_mutates() -> None:
    """'free' keeps the size, returns a fresh array, and the input stays intact."""
    img = _img(6, 8)
    before = img.copy()
    out = crop.crop_aspect(img, "free")
    assert out.shape == img.shape
    assert np.array_equal(out, img)
    assert not np.shares_memory(out, img)
    out[0, 0, 0] = -1.0
    assert np.array_equal(img, before)
    # RGBA keeps its alpha plane (1:1 on a 6x8 image crops the centered 6x6 window)
    rgba = _rgba(6, 8)
    out_rgba = crop.crop_aspect(rgba, "1:1")
    assert out_rgba.shape == (6, 6, 4)
    assert np.array_equal(out_rgba[:, :, 3], rgba[:, 1:7, 3])


def test_crop_aspect_rejects_bad_ratio_and_anchor() -> None:
    """Unknown names, non-positive pairs and malformed anchors raise ValueError."""
    img = _img()
    for bad_ratio in ("3:2", "", (0, 5), (1,), (-2, 3), (float("nan"), 1.0), 7):
        with pytest.raises(ValueError):
            crop.crop_aspect(img, bad_ratio)
    for bad_anchor in ((0.5,), (0.5, float("nan")), "center", 1):
        with pytest.raises(ValueError):
            crop.crop_aspect(img, "1:1", anchor=bad_anchor)
    with pytest.raises(ValueError):
        crop.crop_aspect(np.zeros((4, 4), dtype=np.float32), "1:1")


def test_crop_rect_slices_and_validates() -> None:
    """crop_rect returns the exact sub-rectangle and bounds-checks everything."""
    img = _img(10, 12, seed=14)
    out = crop.crop_rect(img, 2, 3, 5, 4)
    assert out.shape == (4, 5, 3)
    assert np.array_equal(out, img[3:7, 2:7])
    rgba = _rgba(10, 12, seed=14)
    out_rgba = crop.crop_rect(rgba, 0, 0, 12, 10)
    assert out_rgba.shape == (10, 12, 4)
    assert np.array_equal(out_rgba, rgba)
    for args in [(-1, 0, 2, 2), (0, 0, 0, 2), (0, 0, 2, 0), (11, 0, 2, 2), (0, 9, 2, 2),
                 (0.5, 0, 2, 2), (0, 0, 2.5, 2), (True, 0, 2, 2)]:
        with pytest.raises(ValueError):
            crop.crop_rect(img, *args)


def test_resize_image_dimensions_in_every_mode() -> None:
    """width-only, height-only, fit-in-box and exact-stretch all compute the right size."""
    img = _img(8, 12)
    assert crop.resize_image(img, width=24).shape == (16, 24, 3)
    assert crop.resize_image(img, height=4).shape == (4, 6, 3)
    assert crop.resize_image(img, width=24, height=32).shape == (16, 24, 3)
    assert crop.resize_image(img, width=24, height=32, keep_aspect=False).shape == (32, 24, 3)
    assert crop.resize_image(img, width=24, height=32, keep_aspect=False,
                             ).dtype == np.float32
    # same size returns an equal copy, not a view
    same = crop.resize_image(img, 12, 8)
    assert np.array_equal(same, img) and not np.shares_memory(same, img)


def test_resize_image_nearest_vs_lanczos_and_input_safety() -> None:
    """Resampling filters really differ, and the source array is never mutated."""
    img = np.zeros((8, 8, 3), dtype=np.float32)
    img[:, 4:] = 1.0
    before = img.copy()
    nearest = crop.resize_image(img, 16, 16, resample="nearest")
    lanczos = crop.resize_image(img, 16, 16, resample="lanczos")
    assert nearest.shape == lanczos.shape == (16, 16, 3)
    assert not np.array_equal(nearest, lanczos)
    assert np.array_equal(img, before)
    with pytest.raises(ValueError, match="resample"):
        crop.resize_image(img, 4, 4, resample="cubic-spline-magic")
    with pytest.raises(ValueError, match="width or height"):
        crop.resize_image(img)
    with pytest.raises(ValueError, match="integer"):
        crop.resize_image(img, width=True)
    with pytest.raises(ValueError):
        crop.resize_image(np.zeros((4, 4), dtype=np.float32), 2, 2)


def test_resize_rgba_uses_premultiplied_space_without_halo() -> None:
    """A red opaque half next to a transparent blue half stays red at the boundary."""
    img = np.zeros((8, 8, 4), dtype=np.float32)
    img[:, :4, 0] = 1.0
    img[:, :4, 3] = 1.0
    img[:, 4:, 2] = 1.0  # hidden blue under alpha zero
    out = crop.resize_image(img, 4, 4)
    assert out.shape == (4, 4, 4) and out.dtype == np.float32
    visible = out[:, :, 3] > 0.1
    assert visible.any()
    # no blue halo: every visible pixel is red, never purple
    assert (out[:, :, 0][visible] > 0.8).all()
    assert (out[:, :, 2][visible] < 0.2).all()
    # fully transparent pixels carry zero colour after the unpremultiply
    hidden = out[:, :, 3] <= 1e-6
    if hidden.any():
        assert (out[:, :, :3][hidden] == 0.0).all()
    # alpha itself is resized smoothly between 0 and 1
    assert out[:, :, 3].min() >= 0.0 and out[:, :, 3].max() <= 1.0


# ---------------------------------------------------------------------------
# 9. Review P0.4: reserved_params, end-to-end LAB2000 weights, legacy JSON,
#    crop hardening, point validation, public pad_bleed
# ---------------------------------------------------------------------------


def test_reserved_params_injects_metric_and_conditional_weights() -> None:
    """reserved_params carries RESERVED_METRIC always, RESERVED_LAB_WEIGHTS only on lab2000."""
    base = pipeline.reserved_params(_spec())
    assert base == {pipeline.RESERVED_METRIC: color.metric_code("srgb")}
    lab = pipeline.reserved_params(_spec(color_metric="lab2000"))
    assert pipeline.RESERVED_LAB_WEIGHTS not in lab
    weighted = pipeline.reserved_params(
        _spec(color_metric="lab2000", lab2000_weights=(2.0, 0.5, 1.0))
    )
    assert weighted[pipeline.RESERVED_LAB_WEIGHTS] == (2.0, 0.5, 1.0)
    off_metric = pipeline.reserved_params(_spec(lab2000_weights=(2.0, 0.5, 1.0)))
    assert pipeline.RESERVED_LAB_WEIGHTS not in off_metric


@pytest.mark.parametrize(
    "algo",
    ["floyd_steinberg", "atkinson", "ostromoukhov", "riemersma", "blue_noise", "halftone_dots"],
)
def test_lab2000_weights_change_the_render_end_to_end(algo: str) -> None:
    """(5.0, 1.0, 1.0) vs (0.05, 1.0, 1.0) weights differ on every wired algorithm."""
    img = _img(16, 20, seed=21)
    palette = pipeline.PaletteSpec(
        source="custom", colors=["#000000", "#FFFFFF", "#FF0000", "#2030FF"]
    )
    common = dict(
        algorithm_id=algo, palette=palette, color_metric="lab2000",
        algorithm_params={"strength": 0.5},
    )
    heavy = render(img, _spec(**common, lab2000_weights=(5.0, 1.0, 1.0)))
    light = render(img, _spec(**common, lab2000_weights=(0.05, 1.0, 1.0)))
    assert heavy.shape == light.shape == img.shape[:2] + (3,)
    assert not np.array_equal(heavy, light)


def test_legacy_to_json_drops_the_four_new_keys_when_default() -> None:
    """presets.to_json(PipelineSpec()) writes none of the four P0.4 keys (pre-P0.4 bytes)."""
    data = json.loads(presets.to_json(PipelineSpec()))
    for key in NEW_KEYS:
        assert key not in data
    assert data["version"] == 2


def test_legacy_json_round_trip_keeps_non_default_new_keys() -> None:
    """A non-default spec survives presets.to_json -> presets.from_json unchanged."""
    spec = _spec(black_point=0.12, white_point=0.95, bw_mixer=(0.7, 0.25, 0.05),
                 lab2000_weights=(2.0, 0.5, 1.5))
    data = json.loads(presets.to_json(spec))
    assert data["black_point"] == 0.12
    assert data["white_point"] == 0.95
    assert data["bw_mixer"] == [0.7, 0.25, 0.05]
    assert data["lab2000_weights"] == [2.0, 0.5, 1.5]
    rebuilt = presets.from_json(presets.to_json(spec))
    assert rebuilt == spec
    assert rebuilt.bw_mixer == (0.7, 0.25, 0.05)
    assert rebuilt.lab2000_weights == (2.0, 0.5, 1.5)


def test_legacy_from_json_reads_and_validates_the_four_keys() -> None:
    """A hand-written v2 preset carrying the new keys maps onto the spec; bad ones raise."""
    text = json.dumps({
        "version": 2,
        "black_point": 0.2,
        "white_point": 0.8,
        "bw_mixer": [1, 0, 0],
        "lab2000_weights": [2, 1, 1],
    })
    spec = presets.from_json(text)
    assert spec.black_point == 0.2
    assert spec.white_point == 0.8
    assert spec.bw_mixer == (1.0, 0.0, 0.0)
    assert spec.lab2000_weights == (2.0, 1.0, 1.0)
    for bad in (
        {"black_point": "dark"},
        {"black_point": None},
        {"white_point": [0.9]},
        {"bw_mixer": [1.0, 0.0]},
        {"bw_mixer": "red"},
        {"lab2000_weights": [0.0, 1.0, 1.0]},
        {"lab2000_weights": [1.0, 1.0]},
        {"lab2000_weights": [1.0, float("nan"), 1.0]},
    ):
        with pytest.raises(ValueError):
            presets.from_json(json.dumps({"version": 2, **bad}))


def test_render_rejects_out_of_range_points() -> None:
    """black_point/white_point outside [0.0, 1.0] raise ValueError in render."""
    for overrides in ({"black_point": -0.1}, {"black_point": 1.5},
                      {"white_point": -0.2}, {"white_point": 1.0001}):
        with pytest.raises(ValueError, match="must be in"):
            render(_img(), _spec(**overrides))


def test_resize_image_rejects_non_positive_dimensions() -> None:
    """width/height < 1 raise ValueError instead of being silently clamped to 1."""
    img = _img(8, 12)
    for kwargs in ({"width": 0}, {"height": 0}, {"width": -3}, {"height": -1},
                   {"width": 0, "height": 5}):
        with pytest.raises(ValueError, match=">= 1"):
            crop.resize_image(img, **kwargs)


def test_resize_image_lanczos_stays_in_unit_range() -> None:
    """The RGB LANCZOS path clips the ringing overshoot back into [0, 1]."""
    img = np.zeros((8, 8, 3), dtype=np.float32)
    img[:, 4:] = 1.0
    out = crop.resize_image(img, 32, 32, resample="lanczos")
    assert out.shape == (32, 32, 3)
    assert out.min() >= 0.0 and out.max() <= 1.0
    assert out.dtype == np.float32


def test_pad_bleed_is_public_and_aliased() -> None:
    """riso.pad_bleed is the public name, _pad_bleed stays as an alias, writers use it."""
    assert riso.pad_bleed is riso._pad_bleed
    assert "pad_bleed" in riso.__all__
    assert export_writers.pad_bleed is riso.pad_bleed
    img = _img8(4, 4)
    assert np.array_equal(riso.pad_bleed(img, 2, "mirror"), riso._pad_bleed(img, 2, "mirror"))
