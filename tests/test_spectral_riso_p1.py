"""Tests for Lot P1.2: spectral Kubelka-Munk mixing, riso mix_mode, riso_print effect."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import warnings

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path  # noqa: E402

import numpy as np  # noqa: E402
import pytest  # noqa: E402

import lattice.effects.riso_print as riso_print_mod  # noqa: E402,F401
from lattice import color, spectral  # noqa: E402
from lattice.registry import get_effect, resolve_params  # noqa: E402
from lattice.riso import (  # noqa: E402
    MIX_MODES,
    RISO_INKS,
    SpotPlate,
    export_riso,
    preview_overprint,
    preview_overprint_float,
    validate_riso_options,
)

ROOT = Path(__file__).resolve().parents[1]

SNAKE_CASE = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$")

RISO_BLUE = RISO_INKS["blue"]  # (0, 120, 191) = #0078BF
RISO_YELLOW = RISO_INKS["yellow"]  # (255, 232, 0) = #FFE800


def _blue() -> np.ndarray:
    return np.asarray(RISO_BLUE, dtype=np.float32) / 255.0


def _yellow() -> np.ndarray:
    return np.asarray(RISO_YELLOW, dtype=np.float32) / 255.0


def _two_plate_fixture() -> list[SpotPlate]:
    """Yellow plate over the left 8 columns, blue plate over columns 4..7."""
    height, width = 12, 12
    yellow_mask = np.zeros((height, width), dtype=np.uint8)
    blue_mask = np.zeros((height, width), dtype=np.uint8)
    yellow_mask[:, 0:8] = 255
    blue_mask[:, 4:8] = 255
    return [
        SpotPlate(1, "yellow", "#FFE800", RISO_YELLOW, 8 / 12, yellow_mask),
        SpotPlate(2, "blue", "#0078BF", RISO_BLUE, 4 / 12, blue_mask),
    ]


# ---------------------------------------------------------------------------
# lattice.spectral: Kubelka-Munk model
# ---------------------------------------------------------------------------


def test_spectral_modules_import_without_qt() -> None:
    """lattice.spectral, lattice.riso and the riso_print effect never import PySide6."""
    snippet = (
        f"import sys; sys.path.insert(0, {str(ROOT)!r}); "
        "import lattice.spectral, lattice.riso, lattice.effects.riso_print; "
        "assert 'PySide6' not in sys.modules, 'PySide6 was imported'; "
        "assert 'PyQt6' not in sys.modules, 'PyQt6 was imported'"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", snippet],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_srgb_spectrum_roundtrip_under_001_on_whole_cube() -> None:
    """sRGB -> spectrum -> sRGB is faithful to < 0.01 on the whole [0, 1]^3 cube."""
    grid = np.linspace(0.0, 1.0, 9, dtype=np.float32)
    cube = np.stack(np.meshgrid(grid, grid, grid, indexing="ij"), axis=-1).reshape(-1, 3)
    rng = np.random.default_rng(1234)
    random_pts = rng.random((20000, 3), dtype=np.float32)
    corners = np.array(
        [[0, 0, 0], [1, 1, 1], [1, 0, 0], [0, 1, 0], [0, 0, 1], [1, 1, 0], [1, 0, 1], [0, 1, 1]],
        dtype=np.float32,
    )
    for pts in (cube, random_pts, corners):
        refl = spectral.srgb_to_reflectance(pts)
        assert refl.dtype == np.float32
        assert refl.shape == (pts.shape[0], spectral.N_BANDS)
        back = spectral.reflectance_to_srgb(refl)
        assert back.dtype == np.float32 and back.shape == pts.shape
        assert float(np.abs(back - pts).max()) < 0.01


def test_reflectance_stays_in_open_unit_interval() -> None:
    """srgb_to_reflectance always returns a physical reflectance in (0, 1]."""
    rng = np.random.default_rng(7)
    pts = rng.random((20000, 3), dtype=np.float32)
    pts = np.concatenate([pts, np.zeros((1, 3), np.float32), np.ones((1, 3), np.float32)])
    refl = spectral.srgb_to_reflectance(pts)
    assert float(refl.min()) > 0.0
    assert float(refl.max()) <= 1.0


def test_kubelka_munk_ks_and_reflectance_are_inverse() -> None:
    """R = 1 + K/S - sqrt((K/S)^2 + 2 K/S) exactly undoes K/S = (1 - R)^2 / (2 R)."""
    rng = np.random.default_rng(99)
    refl = rng.random((5000, spectral.N_BANDS), dtype=np.float32) * 0.999 + 0.001
    ks = spectral.kubelka_munk_ks(refl)
    assert np.all(np.isfinite(ks)) and float(ks.min()) >= 0.0
    back = spectral.kubelka_munk_reflectance(ks)
    assert float(np.abs(back - refl).max()) < 5e-4
    # Closed form spot checks.
    assert spectral.kubelka_munk_ks(np.ones(3, dtype=np.float32)).max() == pytest.approx(0.0)
    r_half = np.full(3, 0.5, dtype=np.float32)
    assert spectral.kubelka_munk_ks(r_half)[0] == pytest.approx(0.25)
    assert spectral.kubelka_munk_reflectance(np.full(3, 0.25, dtype=np.float32))[0] == (
        pytest.approx(0.5)
    )


def test_spectral_overprint_alpha_zero_returns_canvas_exactly() -> None:
    """alpha = 0 is a strict no-op: the canvas comes back bit-identical."""
    rng = np.random.default_rng(3)
    canvas = rng.random((8, 9, 3), dtype=np.float32)
    alpha = np.zeros((8, 9), dtype=np.float32)
    out = spectral.spectral_overprint(canvas, _blue(), alpha)
    assert np.array_equal(out, canvas)
    # Scalar alpha = 0 on a single colour too.
    white = np.ones(3, dtype=np.float32)
    assert np.array_equal(
        spectral.spectral_overprint(white, _blue(), np.zeros((), dtype=np.float32)), white
    )


def test_spectral_overprint_alpha_one_on_white_tends_to_ink() -> None:
    """A full-opacity layer on white paper reproduces the ink colour."""
    white = np.ones((4, 4, 3), dtype=np.float32)
    alpha = np.ones((4, 4), dtype=np.float32)
    for ink in (_blue(), _yellow(), np.array([0.2, 0.5, 0.8], dtype=np.float32)):
        out = spectral.spectral_overprint(white, ink, alpha)
        assert np.abs(out - ink[None, None, :]).max() < 0.01


def test_spectral_overprint_blue_plus_yellow_is_luminous_green() -> None:
    """Blue riso #0078BF over yellow riso #FFE800 gives a true green: G >> R and G >> B."""
    white = np.ones(3, dtype=np.float32)
    full = np.ones((), dtype=np.float32)
    after_blue = spectral.spectral_overprint(white, _blue(), full)
    green = spectral.spectral_overprint(after_blue, _yellow(), full)
    assert green[1] > green[0] + 0.15
    assert green[1] > green[2] + 0.15
    # Also as a full image layer over white paper.
    canvas = np.ones((6, 6, 3), dtype=np.float32)
    alpha = np.ones((6, 6), dtype=np.float32)
    out = spectral.spectral_overprint(canvas, _blue(), alpha)
    out = spectral.spectral_overprint(out, _yellow(), alpha)
    assert float(out[:, :, 1].min()) > float(out[:, :, 0].max()) + 0.15
    assert float(out[:, :, 1].min()) > float(out[:, :, 2].max()) + 0.15
    # Partial opacity still mixes (0.85, the default ink opacity).
    half = spectral.spectral_overprint(canvas, _blue(), np.full((6, 6), 0.85, np.float32))
    out85 = spectral.spectral_overprint(half, _yellow(), np.full((6, 6), 0.85, np.float32))
    assert float(out85[:, :, 1].min()) > float(out85[:, :, 0].max()) + 0.15
    assert float(out85[:, :, 1].min()) > float(out85[:, :, 2].max()) + 0.15


def test_spectral_overprint_validates_shapes() -> None:
    """Bad canvas, ink or alpha shapes raise a clear ValueError."""
    canvas = np.zeros((4, 4, 3), dtype=np.float32)
    with pytest.raises(ValueError, match="canvas_rgb"):
        spectral.spectral_overprint(np.zeros((4, 4), dtype=np.float32), _blue(), np.zeros((4, 4)))
    with pytest.raises(ValueError, match="ink_rgb"):
        spectral.spectral_overprint(canvas, (0.1, 0.2), np.zeros((4, 4)))
    with pytest.raises(ValueError, match="alpha"):
        spectral.spectral_overprint(canvas, _blue(), np.zeros((3, 3)))
    with pytest.raises(ValueError, match="reflectance_to_srgb"):
        spectral.reflectance_to_srgb(np.zeros((4, 4, 3), dtype=np.float32))
    with pytest.raises(ValueError, match="srgb_to_reflectance"):
        spectral.srgb_to_reflectance(np.zeros((4, 4, 4), dtype=np.float32))


# ---------------------------------------------------------------------------
# lattice.riso: mix_mode integration
# ---------------------------------------------------------------------------


def test_mix_modes_constant_and_validation() -> None:
    """MIX_MODES exposes both modes and every entry point validates mix_mode."""
    assert MIX_MODES == ("multiply", "spectral")
    assert validate_riso_options(mix_mode="spectral") == "#FFFFFF"
    assert validate_riso_options(mix_mode="multiply") == "#FFFFFF"
    with pytest.raises(ValueError, match="mix_mode"):
        validate_riso_options(mix_mode="bogus")
    with pytest.raises(ValueError, match="mix_mode"):
        preview_overprint(_two_plate_fixture(), mix_mode="bogus")


def test_preview_default_is_bit_identical_to_multiply() -> None:
    """Default mix_mode is 100% bit-identical to the historical multiplicative model."""
    plates = _two_plate_fixture()
    default = preview_overprint(plates, paper_color="#F7F4EA", ink_opacity=0.85)
    explicit = preview_overprint(
        plates, paper_color="#F7F4EA", ink_opacity=0.85, mix_mode="multiply"
    )
    assert np.array_equal(default, explicit)
    # And identical to the hand-written transmittance formula.
    paper = np.asarray((247, 244, 234), dtype=np.float32) / 255.0
    canvas = np.broadcast_to(paper[None, None, :], (12, 12, 3)).copy()
    for plate in plates:
        alpha = (plate.mask.astype(np.float32) / 255.0) * np.float32(0.85)
        ink = np.asarray(plate.rgb, dtype=np.float32) / 255.0
        canvas *= 1.0 - alpha[:, :, None] + alpha[:, :, None] * ink[None, None, :]
    assert np.array_equal(default, color.to_rgb8(canvas))


def test_preview_spectral_blue_yellow_green_and_paper_preserved() -> None:
    """mix_mode='spectral' overprints in K/S space: blue + yellow overlap is green."""
    plates = _two_plate_fixture()
    spectral_preview = preview_overprint(
        plates, paper_color="#FFFFFF", ink_opacity=1.0, mix_mode="spectral"
    )
    assert spectral_preview.dtype == np.uint8 and spectral_preview.shape == (12, 12, 3)
    # Unprinted region is exactly the paper.
    assert tuple(int(c) for c in spectral_preview[0, 10]) == (255, 255, 255)
    # Overlap (columns 4..7): luminous green in float terms.
    px = spectral_preview[0, 5].astype(np.float32) / 255.0
    assert px[1] > px[0] + 0.15
    assert px[1] > px[2] + 0.15
    # The spectral preview differs from the multiplicative one.
    multiply_preview = preview_overprint(
        plates, paper_color="#FFFFFF", ink_opacity=1.0, mix_mode="multiply"
    )
    assert not np.array_equal(spectral_preview, multiply_preview)
    # Opacity 0 on spectral mode renders pure paper.
    zero = preview_overprint(plates, paper_color="#D7BE9A", ink_opacity=0.0, mix_mode="spectral")
    assert np.all(zero == np.array((215, 190, 154), dtype=np.uint8))


def test_export_riso_mix_mode_passthrough(tmp_path: Path) -> None:
    """export_riso forwards mix_mode to validation and to the preview."""
    rng = np.random.default_rng(5)
    img = (rng.random((20, 30, 3)) * 255).astype(np.uint8)
    img[:, 0:10] = RISO_YELLOW
    img[:, 10:20] = RISO_BLUE
    img[:, 20:30] = (255, 255, 255)

    # trapping_px=2 makes the lighter yellow plate bleed 2 px into the blue band,
    # so the preview really contains a yellow + blue overlap (columns 10..11).
    res_mul = export_riso(
        img, tmp_path / "mul.pdf", paper_color="#FFFFFF", mix_mode="multiply", trapping_px=2
    )
    res_spec = export_riso(
        img, tmp_path / "spec.pdf", paper_color="#FFFFFF", mix_mode="spectral", trapping_px=2
    )
    for res in (res_mul, res_spec):
        assert res.preview_path is not None and res.preview_path.is_file()
        assert res.pdf_path is not None and res.pdf_path.is_file()
        assert len(res.plate_paths) == 2
    from PIL import Image as PILImage

    with PILImage.open(res_mul.preview_path) as handle:
        mul = np.asarray(handle.convert("RGB"))
    with PILImage.open(res_spec.preview_path) as handle:
        spec = np.asarray(handle.convert("RGB"))
    assert not np.array_equal(mul, spec)
    # Spectral overlap pixel is a luminous green: G clearly above R and B.
    px = spec[10, 11].astype(np.float32) / 255.0
    assert px[1] > px[0] + 0.15
    assert px[1] > px[2] + 0.15

    with pytest.raises(ValueError, match="mix_mode"):
        export_riso(img, tmp_path / "bad.pdf", mix_mode="bogus")


# ---------------------------------------------------------------------------
# lattice.effects.riso_print: real-time riso effect
# ---------------------------------------------------------------------------

EXPECTED_PARAM_IDS = {
    "max_inks",
    "ink_shift_x",
    "ink_shift_y",
    "uneven_ink",
    "dot_gain",
    "paper_grain",
    "ink_opacity",
    "mix_mode",
    "paper",
}


def test_riso_print_effect_is_registered_on_explicit_import() -> None:
    """Importing lattice.effects.riso_print registers id riso_print, label Riso Print."""
    info = get_effect("riso_print")
    assert info.id == "riso_print"
    assert info.name == "Riso Print"
    assert riso_print_mod.riso_print._supports_rgba is True
    assert {spec.id for spec in info.params} == EXPECTED_PARAM_IDS


def test_riso_print_params_pass_contract_rules() -> None:
    """snake_case ids, defaults inside bounds, choice defaults in choices."""
    info = get_effect("riso_print")
    seen: set[str] = set()
    for spec in info.params:
        assert SNAKE_CASE.match(spec.id), spec.id
        assert spec.id not in seen
        seen.add(spec.id)
        if spec.kind in ("float", "int"):
            assert spec.min is not None and spec.max is not None
            assert spec.min <= spec.default <= spec.max
        elif spec.kind == "choice":
            assert spec.choices and spec.default in spec.choices
    resolved = resolve_params(info.params, {})
    assert resolved == {
        "max_inks": 3,
        "ink_shift_x": 0.0,
        "ink_shift_y": 0.0,
        "uneven_ink": 0.0,
        "dot_gain": 0.0,
        "paper_grain": 0.0,
        "ink_opacity": 0.85,
        "mix_mode": "spectral",
        "paper": "cream",
    }
    # Bounds are enforced by resolve_params.
    clamped = resolve_params(
        info.params, {"max_inks": 99, "ink_shift_x": -999.0, "mix_mode": "spectral"}
    )
    assert clamped["max_inks"] == 6
    assert clamped["ink_shift_x"] == -20.0
    with pytest.raises(ValueError, match="invalid choice"):
        resolve_params(info.params, {"paper": "neon"})


def test_riso_print_effect_contract_shapes_rgb_and_rgba() -> None:
    """Default params on check_contract shapes: float32 in [0, 1], same shape, alpha kept."""
    info = get_effect("riso_print")
    params = resolve_params(info.params, {})
    rng = np.random.default_rng(1234)
    for height, width in ((37, 23), (64, 64), (1, 5)):
        for channels in (3, 4):
            img = rng.random((height, width, channels), dtype=np.float32)
            out = info.fn(img.copy(), dict(params), np.random.default_rng(0))
            assert isinstance(out, np.ndarray)
            assert out.dtype == np.float32
            assert out.shape == img.shape
            assert float(out.min()) >= 0.0 and float(out.max()) <= 1.0
            if channels == 4:
                assert np.array_equal(out[:, :, 3], img[:, :, 3])


def test_riso_print_effect_rgba_has_no_halo() -> None:
    """A fully transparent region keeps alpha 0 and stays inside [0, 1] (no halo)."""
    info = get_effect("riso_print")
    params = resolve_params(info.params, {})
    img = np.zeros((12, 12, 4), dtype=np.float32)
    img[:, :, :3] = (1.0, 0.0, 0.0)
    img[:, :, 3] = 1.0
    img[:, 6:, 3] = 0.0  # right half fully transparent
    out = info.fn(img.copy(), dict(params), np.random.default_rng(0))
    assert np.array_equal(out[:, :, 3], img[:, :, 3])
    assert float(out.min()) >= 0.0 and float(out.max()) <= 1.0
    assert np.all(np.isfinite(out))


def test_riso_print_effect_param_sweep_stays_in_range() -> None:
    """Extreme parameter combinations on a small image never leave [0, 1] or change shape."""
    info = get_effect("riso_print")
    base = resolve_params(info.params, {})
    rng = np.random.default_rng(11)
    img = rng.random((23, 37, 3), dtype=np.float32)
    for mix_mode in ("spectral", "multiply"):
        for paper in ("cream", "white", "kraft", "newsprint"):
            params = dict(base)
            params.update(
                {
                    "max_inks": 6,
                    "ink_shift_x": 20.0,
                    "ink_shift_y": -20.0,
                    "uneven_ink": 1.0,
                    "dot_gain": 1.0,
                    "paper_grain": 1.0,
                    "ink_opacity": 0.2,
                    "mix_mode": mix_mode,
                    "paper": paper,
                }
            )
            out = info.fn(img.copy(), params, np.random.default_rng(2))
            assert out.dtype == np.float32 and out.shape == img.shape
            assert float(out.min()) >= 0.0 and float(out.max()) <= 1.0


def test_riso_print_effect_is_deterministic_per_rng() -> None:
    """Same rng seed gives bit-identical output."""
    info = get_effect("riso_print")
    params = resolve_params(info.params, {})
    params.update({"uneven_ink": 0.8, "paper_grain": 0.8, "ink_shift_x": 3.0})
    rng = np.random.default_rng(42)
    img = rng.random((32, 32, 3), dtype=np.float32)
    out1 = info.fn(img.copy(), dict(params), np.random.default_rng(7))
    out2 = info.fn(img.copy(), dict(params), np.random.default_rng(7))
    assert np.array_equal(out1, out2)


def test_riso_print_effect_uniform_paper_image_renders_paper() -> None:
    """An image matching the paper stock produces no plates and renders the paper."""
    info = get_effect("riso_print")
    params = resolve_params(info.params, {})
    img = np.full((16, 16, 3), 247 / 255.0, dtype=np.float32)
    img[:, :, 1] = 244 / 255.0
    img[:, :, 2] = 234 / 255.0
    out = info.fn(img.copy(), dict(params), np.random.default_rng(0))
    assert out.shape == img.shape and out.dtype == np.float32
    assert float(out.min()) >= 0.0 and float(out.max()) <= 1.0
    # No ink: every pixel stays within a hair of the cream paper colour.
    paper = np.array([247, 244, 234], dtype=np.float32) / 255.0
    assert float(np.abs(out - paper[None, None, :]).max()) < 0.02


def test_riso_print_effect_rejects_bad_params_and_shapes() -> None:
    """Invalid mix_mode/paper and non-image input raise ValueError."""
    info = get_effect("riso_print")
    params = resolve_params(info.params, {})
    img = np.zeros((8, 8, 3), dtype=np.float32)
    with pytest.raises(ValueError, match="mix_mode"):
        info.fn(img, {**params, "mix_mode": "bogus"}, np.random.default_rng(0))
    with pytest.raises(ValueError, match="paper"):
        info.fn(img, {**params, "paper": "neon"}, np.random.default_rng(0))
    with pytest.raises(ValueError, match="riso_print expects"):
        info.fn(np.zeros((8, 8), dtype=np.float32), dict(params), np.random.default_rng(0))


# ---------------------------------------------------------------------------
# Lot P1.2 review fixes: float32 stability, input cleaning, banded layers,
# strict mix_mode validation, float32 preview, sanitized riso_print inputs
# ---------------------------------------------------------------------------


def test_kubelka_munk_reflectance_float32_matches_float64_on_dark_inks() -> None:
    """No catastrophic cancellation in float32, even for very dark (huge K/S) values.

    The rationalised form 1 / (1 + k + sqrt(k^2 + 2k)) must agree with the float64
    reference 1 + k - sqrt(k^2 + 2k) to < 1e-3 for every k >= 0, including the K/S of
    black (reflectance clipped at 1e-4, i.e. K/S ~ 5000) and far beyond.
    """
    rng = np.random.default_rng(2024)
    dark_refl = np.concatenate(
        [
            np.full((64, spectral.N_BANDS), 1e-4, dtype=np.float32),  # black ink
            rng.random((4096, spectral.N_BANDS), dtype=np.float32) * 0.02 + 1e-4,
        ]
    )
    ks_from_refl = spectral.kubelka_munk_ks(dark_refl).reshape(-1)
    ks_direct = np.array(
        [0.0, 1e-3, 0.25, 1.0, 10.0, 100.0, 4999.0, 1e5, 1e6, 1e7], dtype=np.float32
    )
    ks = np.concatenate([ks_from_refl, ks_direct])
    r32 = spectral.kubelka_munk_reflectance(ks).astype(np.float64)
    k64 = ks.astype(np.float64)
    r64 = 1.0 + k64 - np.sqrt(k64 * k64 + 2.0 * k64)
    assert float(np.abs(r32 - r64).max()) < 1e-3
    # The black sRGB triple round-trips to a finite, physical reflectance.
    black_ks = spectral.kubelka_munk_ks(spectral.srgb_to_reflectance(np.zeros((1, 3), np.float32)))
    black_r = spectral.kubelka_munk_reflectance(black_ks)
    assert np.all(np.isfinite(black_r)) and float(black_r.min()) > 0.0


def test_spectral_overprint_cleans_nan_inf_and_out_of_range_without_warning() -> None:
    """NaN/Inf canvas, out-of-range/NaN/Inf alpha: cleaned silently, result finite in [0, 1]."""
    rng = np.random.default_rng(8)
    canvas = rng.random((6, 7, 3), dtype=np.float32)
    canvas[0, 0, :] = np.nan
    canvas[1, 1, 2] = np.inf
    canvas[2, 2, 0] = -np.inf
    alpha = rng.random((6, 7), dtype=np.float32)
    alpha[0, 0] = np.nan
    alpha[1, 1] = 2.5  # out of [0, 1] -> clamped to 1
    alpha[2, 2] = -1.0  # -> clamped to 0
    alpha[3, 3] = np.inf
    alpha[4, 4] = -np.inf
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        out = spectral.spectral_overprint(canvas, _blue(), alpha)
    assert out.dtype == np.float32 and out.shape == canvas.shape
    assert np.all(np.isfinite(out))
    assert float(out.min()) >= 0.0 and float(out.max()) <= 1.0
    # Same guarantees through the multi-layer entry point.
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        out2 = spectral.spectral_overprint_layers(canvas, [(_blue(), alpha), (_yellow(), alpha)])
    assert out2.dtype == np.float32 and out2.shape == canvas.shape
    assert np.all(np.isfinite(out2))
    assert float(out2.min()) >= 0.0 and float(out2.max()) <= 1.0


def test_mix_mode_rejects_numpy_arrays_and_non_strings() -> None:
    """0-d/1-d NumPy arrays, numbers, None and bytes are rejected with a clean ValueError."""
    plates = _two_plate_fixture()
    bad_values = (
        np.array("spectral"),
        np.array(["spectral", "multiply"]),
        123,
        None,
        b"spectral",
    )
    for bad in bad_values:
        with pytest.raises(ValueError, match="mix_mode"):
            preview_overprint(plates, mix_mode=bad)
        with pytest.raises(ValueError, match="mix_mode"):
            preview_overprint_float(plates, mix_mode=bad)
        with pytest.raises(ValueError, match="mix_mode"):
            validate_riso_options(mix_mode=bad)
    # np.str_ IS a str subclass and must stay accepted.
    assert preview_overprint(plates, mix_mode=np.str_("multiply")).dtype == np.uint8


def test_spectral_overprint_layers_matches_sequential_and_is_strip_invariant() -> None:
    """Multi-layer accumulation is coherent with sequential overprint, band by band.

    The stacked K/S result must match repeated spectral_overprint calls (which reconvert
    through sRGB between layers) to float round-trip precision, a single layer must be
    bit-identical, and shrinking the strip budget must not change a single bit: the
    banding only bounds peak memory.
    """
    rng = np.random.default_rng(21)
    canvas = rng.random((37, 41, 3), dtype=np.float32) * 0.9 + 0.1  # avoid the black clip
    a1 = rng.random((37, 41), dtype=np.float32)
    a2 = rng.random((37, 41), dtype=np.float32)
    layers = [(_blue(), a1), (_yellow(), a2)]
    stacked = spectral.spectral_overprint_layers(canvas, layers)
    sequential = spectral.spectral_overprint(canvas, _blue(), a1)
    sequential = spectral.spectral_overprint(sequential, _yellow(), a2)
    assert stacked.dtype == np.float32 and stacked.shape == canvas.shape
    # Same physical model: the only differences are the float32 sRGB round-trip between
    # plates in the sequential path, which can saturate at the _REFL_MIN clip on the
    # near-black bands of a saturated ink (K/S ~ 5000 amplifies that clip error). The
    # bulk of the pixels therefore agrees tightly, and the max stays bounded.
    diff = np.abs(stacked - sequential)
    assert float(diff.mean()) < 0.01
    assert float(np.percentile(diff, 99)) < 0.05
    assert float(diff.max()) < 0.15
    # One layer is bit-identical to spectral_overprint.
    single = spectral.spectral_overprint_layers(canvas, [(_blue(), a1)])
    assert np.array_equal(single, spectral.spectral_overprint(canvas, _blue(), a1))
    # No layer at all returns the canvas exactly.
    assert np.array_equal(spectral.spectral_overprint_layers(canvas, []), canvas)
    # Banding never changes the result: a tiny strip budget gives the same bits.
    budget = spectral._STRIP_PIXEL_BUDGET
    spectral._STRIP_PIXEL_BUDGET = 97  # forces many strips on a 37x41 image
    try:
        banded = spectral.spectral_overprint_layers(canvas, layers)
    finally:
        spectral._STRIP_PIXEL_BUDGET = budget
    assert np.array_equal(banded, stacked)
    # The strip height really bounds each band to the pixel budget.
    assert spectral._strip_height(1000) == 262
    assert spectral._strip_height(300000) == 1
    assert spectral._strip_height(1) == spectral._STRIP_PIXEL_BUDGET
    # Blue + yellow stacked in a single call still gives a verifiable green.
    white = np.ones((8, 8, 3), dtype=np.float32)
    full = np.ones((8, 8), dtype=np.float32)
    green = spectral.spectral_overprint_layers(white, [(_blue(), full), (_yellow(), full)])
    assert float(green[:, :, 1].min()) > float(green[:, :, 0].max()) + 0.15
    assert float(green[:, :, 1].min()) > float(green[:, :, 2].max()) + 0.15


def test_preview_overprint_float_matches_uint8_wrapper_and_stays_bit_identical_multiply() -> None:
    """preview_overprint_float returns float32 [0, 1]; the uint8 wrapper quantises it.

    mix_mode='multiply' stays bit-identical to the historical transmittance formula.
    """
    plates = _two_plate_fixture()
    for mode in ("multiply", "spectral"):
        out_f = preview_overprint_float(
            plates, paper_color="#F7F4EA", ink_opacity=0.85, mix_mode=mode
        )
        assert out_f.dtype == np.float32 and out_f.shape == (12, 12, 3)
        assert float(out_f.min()) >= 0.0 and float(out_f.max()) <= 1.0
        out8 = preview_overprint(plates, paper_color="#F7F4EA", ink_opacity=0.85, mix_mode=mode)
        assert out8.dtype == np.uint8
        assert np.array_equal(out8, color.to_rgb8(out_f))
    # multiply float path is bit-identical to the hand-written transmittance loop.
    paper = np.asarray((247, 244, 234), dtype=np.float32) / 255.0
    canvas = np.broadcast_to(paper[None, None, :], (12, 12, 3)).copy()
    for plate in plates:
        alpha = (plate.mask.astype(np.float32) / 255.0) * np.float32(0.85)
        ink = np.asarray(plate.rgb, dtype=np.float32) / 255.0
        canvas *= 1.0 - alpha[:, :, None] + alpha[:, :, None] * ink[None, None, :]
    assert np.array_equal(preview_overprint_float(plates, mix_mode="multiply"), canvas)
    # Spectral float preview: unprinted pixels are exactly the paper, in float too.
    spec_f = preview_overprint_float(
        plates, paper_color="#FFFFFF", ink_opacity=0.0, mix_mode="spectral"
    )
    assert np.all(spec_f == np.float32(1.0))


def test_riso_print_nan_inf_pixels_and_params_no_runtime_warning() -> None:
    """NaN/Inf in the source (RGB and alpha) and in float params: sanitized, no warning."""
    info = get_effect("riso_print")
    params = resolve_params(info.params, {})
    params.update(
        {
            "dot_gain": float("nan"),
            "paper_grain": float("inf"),
            "ink_opacity": float("inf"),
            "ink_shift_x": float("nan"),
            "ink_shift_y": float("-inf"),
            "uneven_ink": float("nan"),
        }
    )
    rng = np.random.default_rng(31)
    img = rng.random((16, 16, 4), dtype=np.float32)
    img[0, 0, 0] = np.nan
    img[1, 1, 3] = np.inf
    img[2, 2, 1] = -np.inf
    img[3, 3, :] = np.nan
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        out = info.fn(img.copy(), dict(params), np.random.default_rng(0))
    assert out.dtype == np.float32 and out.shape == img.shape
    assert np.all(np.isfinite(out))
    assert float(out.min()) >= 0.0 and float(out.max()) <= 1.0
    # The alpha channel is reattached as the cleaned alpha.
    expected_alpha = np.clip(
        np.nan_to_num(img[:, :, 3], nan=0.0, posinf=1.0, neginf=0.0), 0.0, 1.0
    )
    assert np.array_equal(out[:, :, 3], expected_alpha)
