"""Shared fixtures for the Lattice Dither test suite."""

from __future__ import annotations

import os

# Force offscreen Qt during pytest unless the caller explicitly requests visible windows.
# Desktop sessions often export QT_QPA_PLATFORM=wayland;xcb, which defeats setdefault().
if os.environ.get("LATTICE_TESTS_VISIBLE") != "1":
    os.environ["QT_QPA_PLATFORM"] = "offscreen"

import numpy as np
import pytest

from lattice.i18n import set_language
from lattice.types import Image, Palette


@pytest.fixture(autouse=True)
def english_interface() -> None:
    """Pin the interface language to English so UI assertions do not depend on the locale.

    ``tr()`` resolves the language from QSettings, then from the system locale, so on a
    French machine every translated label would come back in French and a test written
    against the English catalogue would fail. The catalogue itself is exercised by
    ``tests/test_i18n.py``, which switches languages explicitly.
    """
    set_language("en")


@pytest.fixture
def rng() -> np.random.Generator:
    """Deterministic generator shared by randomized tests."""
    return np.random.default_rng(0)


@pytest.fixture
def gradient() -> Image:
    """64x64 horizontal grey ramp from black to white."""
    ramp = np.linspace(0.0, 1.0, 64, dtype=np.float32)
    img = np.repeat(ramp[None, :, None], 64, axis=0)
    return np.ascontiguousarray(np.repeat(img, 3, axis=2))


@pytest.fixture
def photo_like(rng: np.random.Generator) -> Image:
    """96x64 smooth pseudo-photographic image."""
    img = rng.random((96, 64, 3), dtype=np.float32)
    for _ in range(3):
        img = (img + np.roll(img, 1, axis=0) + np.roll(img, 1, axis=1)) / 3.0
    return np.ascontiguousarray(np.clip(img, 0.0, 1.0).astype(np.float32))


@pytest.fixture
def pal_bw() -> Palette:
    """Black and white palette."""
    return np.array([[0.0, 0.0, 0.0], [1.0, 1.0, 1.0]], dtype=np.float32)


@pytest.fixture
def pal_4() -> Palette:
    """Black, red, green and white palette."""
    return np.array(
        [[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [1.0, 1.0, 1.0]],
        dtype=np.float32,
    )
