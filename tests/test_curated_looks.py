"""Tests for the eleven curated signature looks shipped in ``presets/looks`` (Lot 5).

The curated looks are a deliverable, not sample data: each one has to open in every
reader the suite ships, render without a fallback, and actually change the picture.
A preset that loads but renders a flat field, or that silently loses its renderer and
falls back on ``pixel``, is a broken deliverable that no exception reports, so these
tests assert the *result*: distinct colours, spread, and a measurable distance from
the input.

Two sources are rendered. A synthetic image, built here and deterministic, keeps the
gate free of committed fixtures; ``docs/00-source.jpg`` resized to 160 px is the real
photograph the looks were tuned on, and it carries the smooth gradient and hard edges a
tone mapping is likely to clip. The photo is deliberately small: the point is to prove
the look renders, not to time it.
"""

from __future__ import annotations

from functools import cache
from pathlib import Path

import numpy as np
import pytest
from PIL import Image as PILImage
from PIL import ImageDraw

import lattice.dither  # noqa: F401  (registers every algorithm)
import lattice.effects  # noqa: F401  (registers every effect)
from lattice import preset as preset_v3
from lattice.color import to_float
from lattice.pipeline import render
from lattice.presets import load_preset
from lattice.registry import get_effect
from lattice.renderers import list_renderers

ROOT = Path(__file__).resolve().parents[1]
LOOKS = ROOT / "presets" / "looks"
PHOTO = ROOT / "docs" / "00-source.jpg"
THUMB = 160

SLUGS = (
    "01_script_slayer_crimson",
    "02_script_slayer_acid",
    "03_braille_midnight",
    "04_pixelsort_diagonal",
    "05_photocopie_grain",
    "06_accent_rouge_riso",
    "07_thermique_ghost",
    "08_erode_seuil_dur",
    "09_vhs_nocturne",
    "10_plotter_gravure",
    "11_ascii_midnight",
    "12_vector_storm",
    "13_marquee_bulbs",
    "14_ghost_sprite",
    "15_cctv_loop",
    "16_night_vision",
    "17_negative_reel",
    "18_signal_tunnel",
    "19_newsprint_cmyk",
    "20_yellow_zine",
    "21_flow_etching",
    "22_amber_telemetry",
    "23_cobalt_wire",
    "24_concrete_drift",
    "25_prism_fracture",
    "26_glyph_sticker",
    "27_braille_stencil",
    "28_aura_sort",
    "29_atlas_barron",
    "30_ribbed_xerox",
    "31_turing_biogrid",
    "32_silo_wireframe",
    "33_dos_archive",
    "34_silver_streak",
    "35_prism_halation",
    "36_aerosol_melt",
    "37_mindful_moss",
    "38_riso_viaduct",
    "39_banknote_engrave",
    "40_bitmap_flora",
    "41_dubois_nocturne",
    "42_turing_woodcut",
    "43_reed_glass",
    "44_eclipse_glass",
    "45_mint_turing_scan",
    "46_peach_type_riso",
    "47_ultraviolet_intaglio",
    "48_copper_topography",
    "49_acid_slit_zine",
)

TRANSPARENCY_SLUGS = (
    "26_glyph_sticker",
    "27_braille_stencil",
    "28_aura_sort",
)

# Thresholds chosen from the shipped renders, with margin: the darkest look (crimson)
# still spans 150 levels, the flattest by luminance (thermal) still spreads 84 in one
# channel, and the least different from its input (pixel sort, a permutation of the
# source) still moves 24 levels on average.
MIN_SPREAD = 10.0
MIN_RANGE = 60
MIN_SHIFT = 15.0
MAX_DOMINANT = 0.8


@cache
def _photo() -> tuple[np.ndarray, np.ndarray]:
    """Return docs/00-source.jpg at 160 px as (float32 source, uint8 reference)."""
    image = PILImage.open(PHOTO).convert("RGB")
    image.thumbnail((THUMB, THUMB))
    return to_float(image), np.asarray(image)


@cache
def _synthetic() -> tuple[np.ndarray, np.ndarray]:
    """Return a structured synthetic image as (float32 source, uint8 reference)."""
    canvas = PILImage.new("RGB", (128, 96))
    draw = ImageDraw.Draw(canvas)
    for y in range(96):
        draw.line([(0, y), (127, y)], fill=(int(255 * y / 95), int(80 + 120 * y / 95),
                                            200 - int(150 * y / 95)))
    draw.ellipse((30, 20, 90, 80), fill=(240, 220, 180))
    draw.rectangle((10, 60, 40, 90), fill=(20, 25, 40))
    draw.line((0, 95, 127, 60), fill=(200, 30, 30), width=3)
    return to_float(canvas), np.asarray(canvas)


def _sources() -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """Return the two render sources keyed by the name the tests parametrise on."""
    return {"synthetic": _synthetic(), "photo": _photo()}


@cache
def _frame(slug: str, source: str) -> np.ndarray:
    """Return the rendered uint8 frame of one look, cached per slug and source."""
    image = _sources()[source][0]
    return render(image, load_preset(LOOKS / f"{slug}.json"))


def _reference(source: str) -> np.ndarray:
    """Return the uint8 input of one source for the distance comparisons."""
    return _sources()[source][1]


@pytest.fixture(scope="module", params=SLUGS)
def slug(request: pytest.FixtureRequest) -> str:
    """Yield every curated look slug once per module for the per-look assertions."""
    return str(request.param)


def test_the_eleven_curated_looks_are_shipped() -> None:
    assert LOOKS.is_dir(), f"{LOOKS} is missing"
    shipped = sorted(
        path.stem for path in LOOKS.glob("*.json") if path.name != "index.json"
    )
    assert shipped == sorted(SLUGS), f"presets/looks holds {shipped}"


def test_every_curated_look_is_a_v3_document(slug: str) -> None:
    text = (LOOKS / f"{slug}.json").read_text(encoding="utf-8")
    preset = preset_v3.from_json(text)
    assert preset.version == preset_v3.PRESET_VERSION
    assert preset.app in {"dither", "glyph", "glitch"}


def test_meta_is_complete(slug: str) -> None:
    preset = preset_v3.load_preset(LOOKS / f"{slug}.json")
    meta = preset.meta
    assert meta["name"].strip(), f"{slug} has no name"
    assert meta["name"] != slug, f"{slug} still uses its file name as a title"
    assert len(meta["description"]) >= 40, f"{slug} has no usable description"
    tags = [str(tag) for tag in meta["tags"]]
    assert len(tags) >= 3, f"{slug} needs at least three tags"
    assert len(set(tags)) == len(tags), f"{slug} repeats a tag"
    assert all(tag == tag.strip().lower() for tag in tags), f"{slug} has an unnormalised tag"


def test_renderer_and_effects_are_registered(slug: str) -> None:
    preset = preset_v3.load_preset(LOOKS / f"{slug}.json")
    assert not preset.warnings, f"{slug} loads with warnings: {preset.warnings}"
    assert preset.renderer["name"] in list_renderers()
    for entry in preset.effects:
        assert entry["stage"] in {"pre", "post"}, f"{slug} has an unstageable effect"
        assert entry["enabled"] is True, f"{slug} ships a disabled effect"
        get_effect(str(entry["name"]))


def test_the_two_readers_agree(slug: str) -> None:
    path = LOOKS / f"{slug}.json"
    legacy = load_preset(path)
    native = preset_v3.to_pipeline_spec(preset_v3.load_preset(path))
    image = _synthetic()[0]
    assert np.array_equal(render(image, legacy), render(image, native)), (
        f"{slug} renders differently through lattice.presets and lattice.preset"
    )


@pytest.mark.parametrize("source", ["synthetic", "photo"])
def test_render_matches_the_source_shape(slug: str, source: str) -> None:
    frame = _frame(slug, source)
    assert frame.shape == _reference(source).shape
    assert frame.dtype == np.uint8


@pytest.mark.parametrize("source", ["synthetic", "photo"])
def test_render_is_not_blank(slug: str, source: str) -> None:
    frame = _frame(slug, source).reshape(-1, 3)
    dominant = np.unique(frame, axis=0, return_counts=True)[1].max() / frame.shape[0]
    assert frame.std(axis=0).max() >= MIN_SPREAD, f"{slug} renders a flat field on {source}"
    assert np.ptp(frame, axis=0).max() >= MIN_RANGE, f"{slug} renders a narrow range on {source}"
    assert dominant < MAX_DOMINANT, f"{slug} floods {dominant:.0%} of {source} with one colour"


@pytest.mark.parametrize("source", ["synthetic", "photo"])
def test_render_differs_from_its_input(slug: str, source: str) -> None:
    shift = np.abs(_frame(slug, source).astype(np.int16)
                   - _reference(source).astype(np.int16)).mean()
    assert shift >= MIN_SHIFT, f"{slug} barely changes {source} ({shift:.1f} levels)"


def test_no_two_looks_render_the_same_frame() -> None:
    frames = {slug: _frame(slug, "photo") for slug in SLUGS}
    for index, left in enumerate(SLUGS):
        for right in SLUGS[index + 1:]:
            assert not np.array_equal(frames[left], frames[right]), (
                f"{left} and {right} render the same frame"
            )


def _cutout_sprite() -> np.ndarray:
    """Return a 96x128 RGBA sprite: a coloured subject on a transparent surround."""
    height, width = 96, 128
    ys, xs = np.mgrid[0:height, 0:width].astype(np.float32)
    mask = ((xs - 64) / 46) ** 2 + ((ys - 48) / 36) ** 2 <= 1.0
    sprite = np.zeros((height, width, 4), dtype=np.float32)
    sprite[:, :, 0] = xs / width
    sprite[:, :, 1] = ys / height
    sprite[:, :, 2] = 0.6 - 0.4 * (xs / width)
    sprite[:, :, 3] = mask.astype(np.float32)
    return sprite


@pytest.mark.parametrize("slug", TRANSPARENCY_SLUGS)
def test_transparency_looks_render_clean_rgba_on_a_cutout(slug: str) -> None:
    """The three transparency looks keep a real alpha channel on a cutout sprite."""
    out = render(_cutout_sprite(), load_preset(LOOKS / f"{slug}.json"))
    assert out.shape == (96, 128, 4), f"{slug} did not return RGBA"
    assert out.dtype == np.uint8
    alpha = out[:, :, 3]
    assert np.all(alpha[[0, 0, -1, -1], [0, -1, 0, -1]] == 0), (
        f"{slug} painted the transparent corners"
    )
    assert np.any(alpha > 0), f"{slug} erased the whole sprite"
    assert np.any((alpha > 0) & (alpha < 255)), f"{slug} has no smooth alpha coverage"
