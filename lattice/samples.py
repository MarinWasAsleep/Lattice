"""Deterministic sample images shipped with Lattice.

The studio opens empty, and a first run has nothing to try. These three samples are
generated analytically with NumPy (no network, no bundled stock photo, no generated
artwork): every pixel is a pure function of its coordinates, so a sample is identical on
every machine and every call. Each one targets a different part of the tool:

* ``studio_sphere`` has a lit sphere, a subtle background gradient and a contrast grid:
  it shows ordered and error-diffusion dithering, halftones and engraving;
* ``chromatic_prism`` is built from saturated bands and crisp geometric shapes: it
  exercises palettes, OKLab distance, pixel sort and VHS-style effects;
* ``cutout_emblem`` carries a real straight-alpha RGBA channel with an opaque centre and
  fully transparent corners: it tests RGBA renders, the checkerboard and alpha-aware
  exports.

The module imports neither Qt nor the application shell: a headless tool may generate the
same sample without a display. ``load_sample`` caches the generated array, so reopening an
example is instant even at 512 px.
"""

from __future__ import annotations

import operator
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache

import numpy as np

from lattice.types import Image

DEFAULT_SAMPLE_SIZE = 512
_MAX_CACHE = 16


@dataclass(frozen=True)
class SampleEntry:
    """One sample offered by the studio: its id, label, description and alpha support."""

    id: str
    name: str
    description: str
    has_alpha: bool


SAMPLES: tuple[SampleEntry, ...] = (
    SampleEntry(
        id="studio_sphere",
        name="Studio Sphere",
        description="Shaded 3D sphere on a subtle gradient with a contrast grid.",
        has_alpha=False,
    ),
    SampleEntry(
        id="chromatic_prism",
        name="Chromatic Prism",
        description="High-dynamic chromatic bands and crisp geometric shapes.",
        has_alpha=False,
    ),
    SampleEntry(
        id="cutout_emblem",
        name="Cutout Emblem (RGBA)",
        description="Clean graphic emblem with true RGBA transparency.",
        has_alpha=True,
    ),
)

_GENERATORS: dict[str, Callable[[int], Image]] = {
    "studio_sphere": lambda size: _studio_sphere(size),
    "chromatic_prism": lambda size: _chromatic_prism(size),
    "cutout_emblem": lambda size: _cutout_emblem(size),
}


def list_samples() -> tuple[SampleEntry, ...]:
    """Return the samples the studio offers, in the order it shows them."""
    return SAMPLES


def load_sample(sample_id: str, size: int = DEFAULT_SAMPLE_SIZE) -> Image:
    """Return one sample as a float32 image in [0, 1], RGB or RGBA.

    The generated array is cached per (sample_id, size); the caller receives a fresh
    contiguous copy, so it may edit the sample without corrupting the cache. An unknown
    id or a non-positive size raises ValueError naming the offending value.
    """
    if sample_id not in _GENERATORS:
        known = ", ".join(entry.id for entry in SAMPLES)
        raise ValueError(f"unknown sample {sample_id!r}; expected one of {known}")
    try:
        side = operator.index(size)
    except TypeError:
        raise ValueError(f"sample size must be an integer, got {size!r}") from None
    if isinstance(size, bool) or side <= 0:
        raise ValueError(f"sample size must be a positive integer, got {size!r}")
    return _cached_sample(sample_id, side).copy()


@lru_cache(maxsize=_MAX_CACHE)
def _cached_sample(sample_id: str, size: int) -> Image:
    """Generate one sample once and keep the float32 array in memory."""
    return _GENERATORS[sample_id](size)


def _coords(size: int) -> tuple[np.ndarray, np.ndarray]:
    """Return pixel-centre coordinates u, v in [-1, 1] for a square canvas."""
    axis = (np.arange(size, dtype=np.float32) + 0.5) / float(size) * 2.0 - 1.0
    return np.meshgrid(axis, axis)


def _studio_sphere(size: int) -> Image:
    """Return a lit sphere on a gradient background with a contrast grid."""
    u, v = _coords(size)
    # A quiet diagonal gradient, a vignette and two frequencies of contrast lines: the
    # background must give dithering something to chew on without competing with the ball.
    diagonal = 0.5 + 0.5 * (0.65 * u - 0.45 * v)
    radius2 = u * u + v * v
    light = 0.035 + 0.30 * diagonal * np.clip(1.08 - 0.16 * radius2, 0.0, 1.0)
    period = max(8, size // 16)
    gx = (np.arange(size) % period == 0)[None, :]
    gy = (np.arange(size) % period == 0)[:, None]
    grid = np.where(gx | gy, np.float32(0.10), np.float32(0.0))
    cell = max(8, size // 8)
    checker = (
        ((np.arange(size)[None, :] // cell + np.arange(size)[:, None] // cell) % 2)
        .astype(np.float32) * 2.0 - 1.0
    ) * np.float32(0.018)
    background = np.stack(
        [light * 0.82 + grid + checker + 0.015,
         light * 0.96 + grid + checker + 0.030,
         light * 1.22 + grid + checker + 0.060],
        axis=2,
    )

    # Contact shadow under the sphere, kept outside the silhouette so the edge stays crisp.
    shadow = np.exp(
        -((u / 0.48) ** 2 + ((v - 0.70) / 0.11) ** 2)
    ).astype(np.float32) * np.float32(0.55)
    outside = (np.hypot(u, v) > 0.64).astype(np.float32)
    background *= (1.0 - shadow * outside)[:, :, None]

    # Unit sphere at the centre; the normal is the sphere point itself.
    sphere_radius = 0.62
    nx = u / sphere_radius
    ny = v / sphere_radius
    rr = nx * nx + ny * ny
    inside = rr <= 1.0
    nz = np.sqrt(np.clip(1.0 - rr, 0.0, 1.0))
    normal = np.stack([nx, ny, nz], axis=2)

    key = np.array([-0.52, -0.58, 0.63], dtype=np.float32)
    key /= np.linalg.norm(key)
    view = np.array([0.0, 0.0, 1.0], dtype=np.float32)
    half = key + view
    half /= np.linalg.norm(half)
    lambert = np.clip(normal @ key, 0.0, 1.0).astype(np.float32)
    specular = np.clip(normal @ half, 0.0, 1.0).astype(np.float32) ** 64
    fresnel = np.clip(1.0 - nz, 0.0, 1.0).astype(np.float32) ** 3

    base = np.array([0.92, 0.29, 0.13], dtype=np.float32)
    cool = np.array([0.18, 0.42, 0.95], dtype=np.float32)
    shade = 0.10 + 0.90 * lambert
    sphere = (
        base[None, None, :] * shade[:, :, None]
        + cool[None, None, :] * (fresnel * 0.45)[:, :, None]
        + specular[:, :, None] * np.float32(0.95)
    )
    # A second, smaller highlight keeps the material readable after posterisation.
    sphere += (
        np.exp(-(((u + 0.16) / 0.10) ** 2 + ((v + 0.18) / 0.10) ** 2))[:, :, None]
        * np.array([0.75, 0.82, 1.0], dtype=np.float32)
        * np.float32(0.85)
    )
    out = np.where(inside[:, :, None], sphere, background)
    return _finish(out)


def _chromatic_prism(size: int) -> Image:
    """Return saturated colour bands crossed by crisp geometric shapes."""
    u, v = _coords(size)
    theta = np.arctan2(v, u)
    radius = np.hypot(u, v)
    phase = 0.5 + 0.5 * np.sin(12.0 * theta + 17.0 * radius)
    bands = np.stack(
        [
            0.5 + 0.5 * np.sin(2.0 * np.pi * (1.35 * u + 0.10)),
            0.5 + 0.5 * np.sin(2.0 * np.pi * (1.20 * v - 0.05)),
            0.5 + 0.5 * np.sin(2.0 * np.pi * (0.95 * (u - v) + 0.30)),
        ],
        axis=2,
    )
    diagonal = np.sin((u * 0.85 + v) * 26.0)
    out = bands * (0.72 + 0.28 * phase[:, :, None])
    out += (diagonal[:, :, None] * np.float32(0.16))

    # A bright triangular prism, a gold disc and a magenta bar: hard edges, flat fields
    # and saturated corners that a palette quantiser has to resolve explicitly.
    p0 = np.array([0.04, -0.62], dtype=np.float32)
    p1 = np.array([0.66, 0.42], dtype=np.float32)
    p2 = np.array([-0.58, 0.48], dtype=np.float32)
    triangle = _inside_triangle(u, v, p0, p1, p2)
    prism = np.stack(
        [0.98 - 0.20 * (u + 1.0) / 2.0, 0.99 - 0.55 * (v + 1.0) / 2.0,
         np.full_like(u, 0.92)],
        axis=2,
    )
    out = np.where(triangle[:, :, None], prism, out)

    disc = (np.hypot(u + 0.52, v + 0.42) <= 0.24)
    gold = np.stack(
        [np.full_like(u, 1.0), 0.72 + 0.22 * (v + 0.42) / 0.24, np.full_like(u, 0.08)],
        axis=2,
    )
    out = np.where(disc[:, :, None], gold, out)
    ring = (np.abs(np.hypot(u + 0.52, v + 0.42) - 0.31) <= 0.028)
    out = np.where(ring[:, :, None], np.array([0.05, 0.03, 0.12], dtype=np.float32), out)

    bar = (u >= 0.58) & (u <= 0.82) & (np.abs(v) <= 0.66)
    cyan = np.stack(
        [0.02 + 0.10 * (v + 0.66) / 1.32, 0.92 - 0.35 * (v + 0.66) / 1.32,
         0.98 - 0.25 * (v + 0.66) / 1.32],
        axis=2,
    )
    out = np.where(bar[:, :, None], cyan, out)
    notch = bar & (np.abs(v) <= 0.055)
    out = np.where(notch[:, :, None], np.array([0.02, 0.02, 0.03], dtype=np.float32), out)
    return _finish(out)


def _cutout_emblem(size: int) -> Image:
    """Return an opaque emblem with a clean halo and fully transparent corners (RGBA)."""
    u, v = _coords(size)
    radius = np.hypot(u, v)
    theta = np.arctan2(v, u)
    aa = np.float32(2.0 / max(size, 1))

    # Crisp badge edge: opaque inside 0.56, then a halo that fades to exactly zero before
    # the corners. The halo is a real alpha ramp, the background is not painted at all.
    badge = np.clip((0.56 + aa * 0.5 - radius) / aa, 0.0, 1.0)
    halo = np.clip((0.72 - radius) / 0.16, 0.0, 1.0) ** 1.6 * np.float32(0.55)
    alpha = np.maximum(badge, halo).astype(np.float32)
    alpha[radius > 0.72] = 0.0

    # Gradient body, a cream star and a dark ring with a transparent inner cut.
    body = np.stack(
        [0.08 + 0.62 * (u + 1.0) / 2.0,
         0.34 + 0.50 * (1.0 - v) / 2.0,
         0.52 + 0.42 * (1.0 - u) / 2.0],
        axis=2,
    )
    star_radius = 0.30 + 0.065 * np.cos(8.0 * theta)
    star = (radius <= star_radius)
    body = np.where(star[:, :, None], np.array([1.0, 0.94, 0.72], dtype=np.float32), body)
    inner_ring = np.abs(radius - 0.405) <= 0.035
    body = np.where(inner_ring[:, :, None], np.array([0.04, 0.05, 0.08], dtype=np.float32), body)

    # Small transparent pips around the ring: true holes in the alpha plane, placed where
    # a checkerboard has to show through without ever touching the opaque centre.
    pip_angle = 10.0 * theta
    pip_center = 0.475
    pips = (
        np.abs(radius - pip_center) <= 0.022
    ) & (np.cos(pip_angle) > 0.90)
    alpha[pips] = 0.0

    halo_colour = np.stack(
        [0.20 + 0.25 * (1.0 - radius),
         0.62 + 0.25 * (1.0 - radius),
         0.92 + 0.08 * (1.0 - radius)],
        axis=2,
    )
    rgb = np.where((badge > 0.0)[:, :, None], body, halo_colour)
    # A fully transparent pixel carries no hidden colour: no channel leaks through later.
    rgb = np.where(alpha[:, :, None] > 0.0, rgb, np.float32(0.0))
    out = np.concatenate([rgb, alpha[:, :, None]], axis=2)
    return _finish(out)


def _inside_triangle(
    u: np.ndarray, v: np.ndarray, p0: np.ndarray, p1: np.ndarray, p2: np.ndarray
) -> np.ndarray:
    """Return a boolean mask of the pixels inside the triangle p0, p1, p2."""
    def side(a: np.ndarray, b: np.ndarray) -> np.ndarray:
        return (u - b[0]) * (a[1] - b[1]) - (a[0] - b[0]) * (v - b[1])

    d0 = side(p0, p1)
    d1 = side(p1, p2)
    d2 = side(p2, p0)
    has_neg = (d0 < 0) | (d1 < 0) | (d2 < 0)
    has_pos = (d0 > 0) | (d1 > 0) | (d2 > 0)
    return ~(has_neg & has_pos)


def _finish(image: np.ndarray) -> Image:
    """Clip, cast to float32 and return a contiguous array (RGB or RGBA)."""
    return np.ascontiguousarray(np.clip(image, 0.0, 1.0), dtype=np.float32)


__all__ = [
    "DEFAULT_SAMPLE_SIZE",
    "SAMPLES",
    "SampleEntry",
    "list_samples",
    "load_sample",
]
