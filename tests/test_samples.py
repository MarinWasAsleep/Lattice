"""Tests for the deterministic built-in sample images (no Qt, no generated artwork)."""

from __future__ import annotations

import ast
from pathlib import Path

import numpy as np
import pytest

from lattice import samples
from lattice.samples import SampleEntry, list_samples, load_sample


def test_list_samples_offers_the_three_contract_entries() -> None:
    """Three stable entries announce their id, label, description and alpha support."""
    entries = list_samples()
    assert entries == samples.SAMPLES
    assert [entry.id for entry in entries] == [
        "studio_sphere",
        "chromatic_prism",
        "cutout_emblem",
    ]
    assert [entry.name for entry in entries] == [
        "Studio Sphere",
        "Chromatic Prism",
        "Cutout Emblem (RGBA)",
    ]
    assert [entry.has_alpha for entry in entries] == [False, False, True]
    assert all(isinstance(entry, SampleEntry) for entry in entries)
    assert all(entry.description for entry in entries)


@pytest.mark.parametrize("entry", list_samples(), ids=lambda entry: entry.id)
def test_load_sample_shape_dtype_range_and_contiguity(entry: SampleEntry) -> None:
    """Every sample is a contiguous float32 image in [0, 1] of the requested size."""
    image = load_sample(entry.id, 96)
    assert image.shape == (96, 96, 4 if entry.has_alpha else 3)
    assert image.dtype == np.float32
    assert image.flags.c_contiguous
    assert float(image.min()) >= 0.0
    assert float(image.max()) <= 1.0
    assert np.isfinite(image).all()


def test_default_size_is_512() -> None:
    """Omitting size yields the documented 512 x 512 preview sample."""
    image = load_sample("studio_sphere")
    assert image.shape == (512, 512, 3)


def test_samples_are_deterministic_across_calls_and_copies() -> None:
    """Generation is a pure function of coordinates and callers never corrupt the cache."""
    for entry in list_samples():
        first = load_sample(entry.id, 64)
        second = load_sample(entry.id, 64)
        assert np.array_equal(first, second)
        first[...] = 0.123
        third = load_sample(entry.id, 64)
        assert np.array_equal(second, third)


def test_unknown_sample_and_bad_size_raise_value_error() -> None:
    """An unknown id and a non-positive or non-integer size are refused explicitly."""
    with pytest.raises(ValueError, match="unknown sample"):
        load_sample("does_not_exist")
    for bad in (0, -4, 3.5, True, "64"):
        with pytest.raises(ValueError, match="size"):
            load_sample("studio_sphere", bad)  # type: ignore[arg-type]


def test_studio_sphere_has_contrast_for_dithering() -> None:
    """The sphere sample has a broad tonal range, a bright highlight and dark background."""
    image = load_sample("studio_sphere", 128)
    assert float(image.max() - image.min()) > 0.6
    assert float(image.std()) > 0.08
    assert float(image.max()) > 0.92
    assert float(image.min()) < 0.12


def test_chromatic_prism_is_high_dynamic_and_saturated() -> None:
    """The prism sample spans saturated hues and near-black to near-white values."""
    image = load_sample("chromatic_prism", 128)
    assert float(image.max() - image.min()) > 0.85
    assert float(image.std()) > 0.15
    channel_span = image.max(axis=2) - image.min(axis=2)
    assert float((channel_span > 0.4).mean()) > 0.25
    assert float(image.min()) < 0.05
    assert float(image.max()) > 0.95


def test_cutout_emblem_has_real_alpha_and_transparent_corners() -> None:
    """The emblem is RGBA with an opaque centre, transparent corners and visible holes."""
    image = load_sample("cutout_emblem", 128)
    assert image.shape == (128, 128, 4)
    alpha = image[:, :, 3]
    assert float(alpha[0, 0]) == 0.0
    assert float(alpha[0, -1]) == 0.0
    assert float(alpha[-1, 0]) == 0.0
    assert float(alpha[-1, -1]) == 0.0
    assert float(image[64, 64, 3]) == 1.0
    assert float((alpha == 0.0).mean()) > 0.15
    assert float((alpha == 1.0).mean()) > 0.15
    assert np.any((alpha > 0.0) & (alpha < 1.0)), "the halo must carry a real alpha ramp"
    # Hidden colour under fully transparent pixels stays black, never leaking a fringe.
    assert np.all(image[alpha == 0.0, :3] == 0.0)


def test_samples_module_never_imports_pyside6() -> None:
    """The sample generators are pure NumPy and Pillow, usable without a display."""
    root = Path(samples.__file__).resolve()
    tree = ast.parse(root.read_text(encoding="utf-8"), filename=str(root))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module] if node.module else []
        else:
            continue
        for name in names:
            assert not name.startswith("PySide6"), name
