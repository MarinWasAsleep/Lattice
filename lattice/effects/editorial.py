"""Editorial and glitch effects: film grain, photocopy, fluted glass, slit scan and more.

Every effect here is a whole-frame look with native straight-alpha RGBA support: the colour
travels premultiplied whenever pixels move, and the hidden colour under a transparent pixel
is dropped so the void never picks up a fringe. Values come out clipped to [0, 1] as
float32, on any frame shape down to a single row.
"""

from __future__ import annotations

import math

import numpy as np

from lattice import color
from lattice.color import merge_alpha
from lattice.registry import register_effect
from lattice.types import Image, ParamSpec

# Colour under a (nearly) transparent pixel is dropped: the void stays empty.
_ALPHA_EPS = 1e-4

# ParamSpec labels are keys of the frozen i18n catalogue (lattice/i18n/*.json), which this
# card does not own: no catalogue entry may be added from here. LABEL_NOTES records the
# honest reading of each reused label, the way bytemosh and ntsc do.
LABEL_NOTES: dict[str, str] = {
    "size": "the grain size: 1 is a per-pixel grain, 4 a coarse one",
    "halation": "the halo of red-orange light bleeding around the highlights",
    "contrast": "how hard the tone curve snaps to black or paper white",
    "toner_bleed": "how far the toner spreads before the edge hardens again",
    "dust": "how many specks and fine scratches the copy picked up",
    "flutes": "the number of flutes across the frame",
    "distortion": "how far each flute refracts the image",
    "frost": "the frosted diffusion, blurring the refracted image",
    "position": "where the slit sits along the axis",
    "width": "how far the frame stretches away from the slit",
    "orientation": "the axis the slit runs on",
    "curve": "the stretch envelope: linear, waving or mirrored",
    "thickness": "the outline weight, in full-resolution pixels",
    "color_hex": "the outline ink: fixed black or white, or derived from the subject",
}

_FILM_PARAMS = (
    ParamSpec("amount", "Amount", "float", 0.25, 0.0, 1.0, 0.01),
    ParamSpec("size", "Scale", "float", 1.2, 1.0, 4.0, 0.1),
    ParamSpec("halation", "Glow", "float", 0.2, 0.0, 1.0, 0.01),
    ParamSpec("monochrome", "Monochrome", "bool", False),
    ParamSpec("seed", "Seed", "int", 0, 0, 2**31 - 1, 1),
)

_PHOTOCOPY_PARAMS = (
    ParamSpec("threshold", "Threshold", "float", 0.5, 0.1, 0.9, 0.01),
    ParamSpec("contrast", "Contrast", "float", 0.7, 0.0, 1.0, 0.01),
    ParamSpec("toner_bleed", "Spread", "float", 0.25, 0.0, 1.0, 0.01),
    ParamSpec("dust", "Noise", "float", 0.15, 0.0, 1.0, 0.01),
    ParamSpec("seed", "Seed", "int", 0, 0, 2**31 - 1, 1),
)

_FLUTED_PARAMS = (
    ParamSpec("flutes", "Count", "int", 28, 4, 120, 1),
    ParamSpec("distortion", "Amount", "float", 0.45, 0.0, 1.0, 0.01),
    ParamSpec("angle", "Angle", "float", 0.0, 0.0, 180.0, 1.0),
    ParamSpec("frost", "Pre-blur", "float", 0.1, 0.0, 1.0, 0.01),
)

_SLIT_AXES: tuple[str, ...] = ("horizontal", "vertical")
_SLIT_CURVES: tuple[str, ...] = ("linear", "wave", "mirror")
_SLIT_PARAMS = (
    ParamSpec("orientation", "Axis", "choice", "horizontal", choices=_SLIT_AXES),
    ParamSpec("position", "Phase", "float", 0.5, 0.0, 1.0, 0.01),
    ParamSpec("width", "Thickness", "float", 0.15, 0.01, 1.0, 0.01),
    ParamSpec("curve", "Style", "choice", "linear", choices=_SLIT_CURVES),
)

_ANAGLYPH_MODES: tuple[str, ...] = ("red_cyan", "dubois", "magenta_green")
_ANAGLYPH_PARAMS = (
    ParamSpec("offset", "Offset X", "float", 6.0, 0.0, 30.0, 0.5, unit="px"),
    ParamSpec("angle", "Angle", "float", 0.0, 0.0, 180.0, 1.0),
    ParamSpec("mode", "Mode", "choice", "red_cyan", choices=_ANAGLYPH_MODES),
)

# Dubois's optimised anaglyph pair: each eye's colour is a linear mix of the other eye's
# channels, which keeps far more colour than a plain red/cyan split. The two matrices are the
# published pair and their rows sum to one, so a neutral grey seen by both eyes comes back
# neutral. Values may leave [0, 1] on saturated input; the frame is clipped afterwards.
_DUBOIS_LEFT = np.array(
    [
        [0.437, 0.449, 0.164],
        [-0.062, -0.062, -0.024],
        [-0.048, -0.050, -0.017],
    ],
    dtype=np.float32,
)
_DUBOIS_RIGHT = np.array(
    [
        [-0.011, -0.032, -0.007],
        [0.377, 0.761, 0.009],
        [-0.026, -0.093, 1.234],
    ],
    dtype=np.float32,
)

_OUTLINE_INKS: tuple[str, ...] = ("black", "white", "auto_dark", "auto_light")
_OUTLINE_MODES: tuple[str, ...] = ("alpha", "edges")
_OUTLINE_PARAMS = (
    ParamSpec("thickness", "Thickness", "int", 1, 1, 8, 1, unit="px"),
    ParamSpec("color_hex", "Colour", "choice", "black", choices=_OUTLINE_INKS),
    ParamSpec("mode", "Mode", "choice", "alpha", choices=_OUTLINE_MODES),
    ParamSpec("threshold", "Threshold", "float", 0.3, 0.05, 0.95, 0.01),
)


def _planes(img: Image) -> tuple[np.ndarray, np.ndarray | None]:
    """Return the float32 (H, W, 3) colour of img and its (H, W) alpha, or None when opaque.

    Non-finite pixels are normalised on the way in, so no effect can carry a NaN into a
    convolution, a difference or the output frame.
    """
    data = np.nan_to_num(
        np.asarray(img, dtype=np.float32), nan=0.0, posinf=1.0, neginf=0.0
    )
    if data.ndim != 3 or data.shape[2] not in (3, 4):
        raise ValueError(f"editorial effects need an (H, W, 3) frame, got shape {data.shape}")
    if data.shape[2] == 4:
        return (
            np.ascontiguousarray(data[:, :, :3], dtype=np.float32),
            np.ascontiguousarray(data[:, :, 3], dtype=np.float32),
        )
    return np.ascontiguousarray(data, dtype=np.float32), None


def _recombine(rgb: np.ndarray, alpha: np.ndarray | None) -> Image:
    """Clip the colour to [0, 1], reattach the alpha and clear the hidden colour."""
    clipped = np.clip(np.asarray(rgb, dtype=np.float32), 0.0, 1.0)
    if alpha is None:
        return np.ascontiguousarray(clipped, dtype=np.float32)
    merged = merge_alpha(clipped, np.clip(alpha, 0.0, 1.0))
    merged[:, :, :3][merged[:, :, 3] <= _ALPHA_EPS] = 0.0
    return np.ascontiguousarray(merged, dtype=np.float32)


def _generator(seed: int, rng: np.random.Generator) -> np.random.Generator:
    """Return the noise source: `seed` offsets the pipeline rng, so both drive the effect."""
    return np.random.default_rng([int(seed), int(rng.integers(0, 2**32))])


def _sample(planes: np.ndarray, xs: np.ndarray, ys: np.ndarray) -> np.ndarray:
    """Bilinearly sample an (H, W, C) stack at float coordinates, clamping at the edges."""
    height, width = planes.shape[:2]
    grid_x, grid_y = np.broadcast_arrays(
        np.asarray(xs, dtype=np.float32), np.asarray(ys, dtype=np.float32)
    )
    x0 = np.floor(grid_x).astype(np.intp)
    y0 = np.floor(grid_y).astype(np.intp)
    fx = (grid_x - x0).astype(np.float32)[..., None]
    fy = (grid_y - y0).astype(np.float32)[..., None]
    np.clip(x0, 0, width - 1, out=x0)
    np.clip(y0, 0, height - 1, out=y0)
    x1 = np.clip(x0 + 1, 0, width - 1)
    y1 = np.clip(y0 + 1, 0, height - 1)
    one = np.float32(1.0)
    top = planes[y0, x0] * (one - fx) + planes[y0, x1] * fx
    bottom = planes[y1, x0] * (one - fx) + planes[y1, x1] * fx
    return np.ascontiguousarray(top * (one - fy) + bottom * fy, dtype=np.float32)


def _resample(stack: np.ndarray, height: int, width: int) -> np.ndarray:
    """Bilinearly resample an (h, w, c) stack onto a height x width grid."""
    rows, cols = stack.shape[:2]
    if (rows, cols) == (height, width):
        return np.ascontiguousarray(stack, dtype=np.float32)
    ys = (np.arange(height, dtype=np.float32)[:, None] + np.float32(0.5)) * np.float32(
        rows / height
    ) - np.float32(0.5)
    xs = (np.arange(width, dtype=np.float32)[None, :] + np.float32(0.5)) * np.float32(
        cols / width
    ) - np.float32(0.5)
    return _sample(stack, xs, ys)


def _warp(
    rgb: np.ndarray,
    alpha: np.ndarray | None,
    xs: np.ndarray,
    ys: np.ndarray,
    sigma: float,
) -> tuple[np.ndarray, np.ndarray | None]:
    """Sample the frame at warped coordinates, premultiplied on RGBA, then blur if asked.

    A pixel dragged over the void brings its coverage along, so the refracted edge keeps its
    colour instead of picking up a dark fringe; the colour comes back straight (unpremultiplied)
    and the alpha travels with it.
    """
    if alpha is None:
        sampled = _sample(rgb, xs, ys)
        return (color.gaussian_blur(sampled, sigma) if sigma > 0.0 else sampled), None
    planes = _sample(rgb * alpha[:, :, None], xs, ys)
    coverage = np.clip(_sample(alpha[:, :, None], xs, ys), 0.0, 1.0)
    if sigma > 0.0:
        planes = color.gaussian_blur(planes, sigma)
        coverage = color.gaussian_blur(coverage, sigma)
    visible = np.maximum(coverage, np.float32(_ALPHA_EPS))
    return planes / visible, coverage[:, :, 0]


def _midtones(lum: np.ndarray) -> np.ndarray:
    """Return the film-grain weight that peaks at mid grey: silver halide responds there."""
    peak = np.float32(4.0) * lum * (np.float32(1.0) - lum)
    return np.float32(0.5) + np.float32(0.5) * peak


def _grain_field(
    generator: np.random.Generator,
    height: int,
    width: int,
    size: float,
    monochrome: bool,
) -> np.ndarray:
    """Return the (H, W, 3) grain field in [-1, 1], shared or per channel."""
    step = max(1.0, float(size))
    rows = max(1, int(math.ceil(height / step)))
    cols = max(1, int(math.ceil(width / step)))
    channels = 1 if monochrome else 3
    noise = generator.random((rows, cols, channels), dtype=np.float32)
    noise = noise * np.float32(2.0) - np.float32(1.0)
    field = _resample(noise, height, width)
    return np.repeat(field, 3, axis=2) if monochrome else field


def _halo_mask(lum: np.ndarray, sigma: float) -> np.ndarray:
    """Return the blurred highlight mask that feeds the halation glow."""
    highlight = np.clip((lum - np.float32(0.62)) / np.float32(0.38), 0.0, 1.0)
    return color.gaussian_blur(highlight, max(sigma, 0.5))


def _envelope(delta: np.ndarray, curve: str) -> np.ndarray:
    """Return the slit-scan stretch envelope of one curve shape."""
    if curve == "wave":
        return (np.sin(np.float64(2.0 * math.pi) * delta) * 0.5).astype(np.float32)
    if curve == "mirror":
        return np.abs(delta)
    return delta


def _edge_magnitude(rgb: np.ndarray, alpha: np.ndarray | None = None) -> np.ndarray:
    """Return the edge magnitude of the luminance, ignoring the one-pixel frame border.

    On a frame with coverage the gradient is read on the premultiplied colour, so the colour
    hidden under a transparent pixel can neither raise an edge nor move one: only what the
    frame shows and where it stops.
    """
    lum = color.luminance(rgb if alpha is None else rgb * alpha[:, :, None])
    across = np.zeros_like(lum)
    down = np.zeros_like(lum)
    if lum.shape[1] > 2:
        across[:, 1:-1] = (lum[:, 2:] - lum[:, :-2]) * np.float32(0.5)
    if lum.shape[0] > 2:
        down[1:-1, :] = (lum[2:, :] - lum[:-2, :]) * np.float32(0.5)
    return np.hypot(across, down).astype(np.float32)


def _shift(mask: np.ndarray, dy: int, dx: int) -> np.ndarray:
    """Return a boolean mask translated by (dy, dx), the gap filled with False."""
    out = np.zeros_like(mask, dtype=bool)
    height, width = mask.shape
    out[
        max(0, dy) : height + min(0, dy), max(0, dx) : width + min(0, dx)
    ] = mask[
        max(0, -dy) : height + min(0, -dy), max(0, -dx) : width + min(0, -dx)
    ]
    return out


def _dilate(mask: np.ndarray, radius: int) -> np.ndarray:
    """Grow a boolean mask by radius pixels along the four axes."""
    out = np.array(mask, dtype=bool, copy=True)
    for _ in range(max(0, int(radius))):
        grown = out.copy()
        for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            grown |= _shift(out, dy, dx)
        out = grown
    return out


def _outline_ink(
    kind: str,
    rgb: np.ndarray,
    silhouette: np.ndarray,
    alpha: np.ndarray | None = None,
) -> np.ndarray:
    """Return the outline colour: a fixed ink, or a darker or lighter shade of the subject.

    A derived ink is measured on the pixels the frame shows, so the colour hidden under the
    void can neither tint the rim nor move its shade.
    """
    if kind == "white":
        return np.array([1.0, 1.0, 1.0], dtype=np.float32)
    if kind in ("auto_dark", "auto_light"):
        visible = np.ones(silhouette.shape, dtype=bool) if alpha is None else alpha > np.float32(
            _ALPHA_EPS
        )
        subject = rgb[silhouette & visible]
        if not subject.size:
            subject = rgb[visible] if bool(visible.any()) else np.zeros((1, 3), dtype=np.float32)
        mean = subject.mean(axis=0).astype(np.float32)
        if kind == "auto_dark":
            return np.clip(mean * np.float32(0.45), 0.0, 1.0).astype(np.float32)
        return np.clip(mean + (np.float32(1.0) - mean) * np.float32(0.6), 0.0, 1.0).astype(
            np.float32
        )
    return np.array([0.0, 0.0, 0.0], dtype=np.float32)


@register_effect(
    "film_grain",
    "Film Grain",
    _FILM_PARAMS,
    starter={"amount": 0.35, "size": 1.2, "halation": 0.25, "monochrome": False, "seed": 0},
)
def film_grain(img: Image, params: dict, rng: np.random.Generator) -> Image:
    """Add organic silver-halide grain, strongest in the midtones, plus a halation glow.

    The grain is drawn coarse then resampled, so it clumps like film rather than sparkling
    per pixel; ``monochrome`` shares one grain across the three channels, as a single emulsion
    layer does, and the halation bleeds a red-orange halo around the highlights, which is what
    the light scattering back off the film base does.
    """
    rgb, alpha = _planes(img)
    amount = float(np.clip(float(params.get("amount", 0.25)), 0.0, 1.0))
    size = float(params.get("size", 1.2))
    halation = float(np.clip(float(params.get("halation", 0.2)), 0.0, 1.0))
    monochrome = bool(params.get("monochrome", False))
    if amount <= 0.0 and halation <= 0.0:
        return _recombine(rgb, alpha)
    height, width = rgb.shape[:2]
    # On a frame with coverage every luminance is read on the premultiplied colour, so a
    # background hidden under the void, white or not, cannot raise a grain weight nor glow.
    coverage = None if alpha is None else alpha[:, :, None]
    out = rgb
    if amount > 0.0:
        grain = _grain_field(
            _generator(int(params.get("seed", 0)), rng), height, width, size, monochrome
        )
        lit = rgb if coverage is None else rgb * coverage
        weight = _midtones(color.luminance(lit))[:, :, None]
        out = out + grain * np.float32(amount * 0.35) * weight
    if halation > 0.0:
        glow = out if coverage is None else out * coverage
        halo = _halo_mask(color.luminance(glow), 1.0 + 3.0 * size) * np.float32(halation * 0.6)
        tint = np.array([1.0, 0.36, 0.12], dtype=np.float32)
        out = out + tint * halo[:, :, None]
    return _recombine(out, alpha)


@register_effect(
    "photocopy",
    "Photocopy",
    _PHOTOCOPY_PARAMS,
    starter={"threshold": 0.5, "contrast": 0.8, "toner_bleed": 0.3, "dust": 0.3, "seed": 0},
)
def photocopy(img: Image, params: dict, rng: np.random.Generator) -> Image:
    """Turn the frame into a hard Xerox copy: clipped contrast, toner bleed and dust.

    The tone curve is a logistic around ``threshold``, so the image snaps to toner black or
    paper white; the toner then bleeds, is re-hardened, and the sheet picks up specks and a
    few fine scratches. The result is deliberately monochrome: a photocopy has one ink.
    """
    rgb, alpha = _planes(img)
    threshold = float(params.get("threshold", 0.5))
    contrast = float(np.clip(float(params.get("contrast", 0.7)), 0.0, 1.0))
    bleed = float(np.clip(float(params.get("toner_bleed", 0.25)), 0.0, 1.0))
    dust = float(np.clip(float(params.get("dust", 0.15)), 0.0, 1.0))
    height, width = rgb.shape[:2]
    hardness = np.float32(8.0 + 200.0 * contrast)
    if alpha is None:
        lum = color.luminance(rgb)
    else:
        # The sheet is composited over paper white before the tone curve, so the colour
        # hidden under a transparent pixel never reaches the threshold.
        lum = color.luminance(rgb * alpha[:, :, None] + (np.float32(1.0) - alpha[:, :, None]))
    exponent = np.clip(hardness * (lum - np.float32(threshold)), -30.0, 30.0)
    coverage = np.float32(1.0) / (np.float32(1.0) + np.exp(exponent))
    if bleed > 0.0:
        sigma = 0.6 + 2.4 * bleed
        if alpha is None:
            spread = color.gaussian_blur(coverage, sigma)
        else:
            # Alpha-weighted bleed: the toner only spreads from the pixels the frame shows,
            # so the void cannot bleed a dark edge in from under the coverage.
            shown = color.gaussian_blur(coverage * alpha, sigma)
            weight = np.maximum(color.gaussian_blur(alpha, sigma), np.float32(_ALPHA_EPS))
            spread = shown / weight
        coverage = np.clip(
            (spread - np.float32(0.5)) * np.float32(1.0 + 3.0 * bleed) + np.float32(0.5),
            0.0,
            1.0,
        )
    if dust > 0.0:
        generator = _generator(int(params.get("seed", 0)), rng)
        void = generator.random((height, width), dtype=np.float32) < np.float32(dust * 0.02)
        coverage = np.where(void, np.float32(0.0), coverage)
        speck = generator.random((height, width), dtype=np.float32) < np.float32(dust * 0.004)
        coverage = np.where(speck, np.float32(1.0), coverage)
        scratch = generator.random((1, width), dtype=np.float32) < np.float32(dust * 0.15)
        coverage = np.where(scratch, np.float32(0.0), coverage)
    paper = np.repeat((np.float32(1.0) - coverage)[:, :, None], 3, axis=2)
    return _recombine(paper, alpha)


@register_effect(
    "fluted_glass",
    "Fluted Glass",
    _FLUTED_PARAMS,
    starter={"flutes": 28, "distortion": 0.5, "angle": 0.0, "frost": 0.1},
)
def fluted_glass(img: Image, params: dict, rng: np.random.Generator) -> Image:
    """Refract the frame through a reeded glass: parallel half-cylinders, plus a frosted blur.

    Each flute is a half-cylinder refracting along its own profile, with a hard seam where
    two flutes meet, so the reeding shows as separate cannelures rather than one soft wave;
    the flute count spans the frame projection at any ``angle``, and ``frost`` diffuses what
    comes through.
    """
    rgb, alpha = _planes(img)
    height, width = rgb.shape[:2]
    flutes = max(1, int(params.get("flutes", 28)))
    distortion = float(np.clip(float(params.get("distortion", 0.45)), 0.0, 1.0))
    angle = math.radians(float(params.get("angle", 0.0)))
    frost = float(np.clip(float(params.get("frost", 0.1)), 0.0, 1.0))
    ys, xs = np.mgrid[0:height, 0:width].astype(np.float32)
    cos_t = math.cos(angle)
    sin_t = math.sin(angle)
    if distortion <= 0.0:
        sx, sy = xs, ys
    else:
        along = np.float64(xs) * cos_t + np.float64(ys) * sin_t
        low = min(0.0, (width - 1) * cos_t) + min(0.0, (height - 1) * sin_t)
        high = max(0.0, (width - 1) * cos_t) + max(0.0, (height - 1) * sin_t)
        extent = max(high - low, 1.0)
        # Each flute is a half-cylinder: the sample is pushed along the refraction profile of
        # a cylinder, u / sqrt(1 + u * u), and the profile jumps at every joint, which is what
        # makes the reeding read as separate flutes with hard seams instead of one soft wave.
        phase = np.mod((along - low) / extent * flutes, 1.0)
        u = np.float32(2.0) * phase.astype(np.float32) - np.float32(1.0)
        profile = u / np.sqrt(np.float32(1.0) + u * u)
        shift = profile * np.float32(distortion * extent / flutes)
        sx = xs + shift * np.float32(cos_t)
        sy = ys + shift * np.float32(sin_t)
    warped, warped_alpha = _warp(rgb, alpha, sx, sy, 3.0 * frost)
    return _recombine(warped, warped_alpha)


@register_effect(
    "slit_scan",
    "Slit Scan",
    _SLIT_PARAMS,
    starter={"orientation": "horizontal", "position": 0.5, "width": 0.25, "curve": "linear"},
)
def slit_scan(img: Image, params: dict, rng: np.random.Generator) -> Image:
    """Stretch the frame away from a slit, the way a moving slit exposure smears time.

    Pixels near ``position`` stay put and the ones further away are sampled from a coordinate
    pushed outwards, with a linear, waving or mirrored envelope: the frame appears to flow
    through the slit rather than being blurred across it.
    """
    rgb, alpha = _planes(img)
    height, width = rgb.shape[:2]
    orientation = str(params.get("orientation", "horizontal"))
    if orientation not in _SLIT_AXES:
        raise ValueError(f"unknown slit scan orientation: {orientation!r}")
    curve = str(params.get("curve", "linear"))
    if curve not in _SLIT_CURVES:
        raise ValueError(f"unknown slit scan curve: {curve!r}")
    position = float(np.clip(float(params.get("position", 0.5)), 0.0, 1.0))
    share = float(np.clip(float(params.get("width", 0.15)), 0.0, 1.0))
    reach = np.float32(share)
    ys, xs = np.mgrid[0:height, 0:width].astype(np.float32)
    if orientation == "horizontal":
        extent = max(width - 1, 1)
        along = xs / np.float32(extent)
        shift = _envelope(along - np.float32(position), curve) * reach * np.float32(extent)
        sx, sy = xs + shift, ys
    else:
        extent = max(height - 1, 1)
        along = ys / np.float32(extent)
        shift = _envelope(along - np.float32(position), curve) * reach * np.float32(extent)
        sx, sy = xs, ys + shift
    warped, warped_alpha = _warp(rgb, alpha, sx, sy, 0.0)
    return _recombine(warped, warped_alpha)


@register_effect(
    "anaglyph_3d",
    "Anaglyph 3D",
    _ANAGLYPH_PARAMS,
    starter={"offset": 8.0, "angle": 0.0, "mode": "red_cyan"},
)
def anaglyph_3d(img: Image, params: dict, rng: np.random.Generator) -> Image:
    """Separate the frame into a stereo pair and recombine it as an anaglyph.

    The two eyes are the frame sampled half an ``offset`` apart along ``angle``; the mode
    decides how their channels are put back together: a plain red eye against a cyan one, the
    Dubois matrices that keep far more colour, or magenta against green.
    """
    rgb, alpha = _planes(img)
    height, width = rgb.shape[:2]
    offset = float(params.get("offset", 6.0))
    angle = math.radians(float(params.get("angle", 0.0)))
    mode = str(params.get("mode", "red_cyan"))
    if mode not in _ANAGLYPH_MODES:
        raise ValueError(f"unknown anaglyph mode: {mode!r}")
    if offset <= 0.0:
        return _recombine(rgb, alpha)
    ys, xs = np.mgrid[0:height, 0:width].astype(np.float32)
    reach = np.float32(offset * 0.5)
    dx = np.float32(math.cos(angle)) * reach
    dy = np.float32(math.sin(angle)) * reach
    left, _ = _warp(rgb, alpha, xs - dx, ys - dy, 0.0)
    right, _ = _warp(rgb, alpha, xs + dx, ys + dy, 0.0)
    if mode == "red_cyan":
        combined = np.stack([left[:, :, 0], right[:, :, 1], right[:, :, 2]], axis=2)
    elif mode == "magenta_green":
        combined = np.stack([left[:, :, 0], right[:, :, 1], left[:, :, 2]], axis=2)
    else:
        combined = np.einsum("...c,rc->...r", left, _DUBOIS_LEFT) + np.einsum(
            "...c,rc->...r", right, _DUBOIS_RIGHT
        )
    return _recombine(combined, alpha)


@register_effect(
    "pixel_outline",
    "Pixel Outline",
    _OUTLINE_PARAMS,
    starter={"thickness": 2, "color_hex": "black", "mode": "alpha", "threshold": 0.3},
)
def pixel_outline(img: Image, params: dict, rng: np.random.Generator) -> Image:
    """Draw a clean outline around the silhouettes or around the strong edges of the frame.

    In ``alpha`` mode the silhouette is what the frame actually shows, so a sticker or a
    sprite gains a crisp rim and the outline becomes visible ink; a frame without alpha uses
    its luminance against ``threshold`` instead. In ``edges`` mode the rim follows the strong
    luminance edges. ``color_hex`` picks a fixed ink or derives it from the subject.
    """
    rgb, alpha = _planes(img)
    thickness = max(1, int(params.get("thickness", 1)))
    ink = str(params.get("color_hex", "black"))
    if ink not in _OUTLINE_INKS:
        raise ValueError(f"unknown pixel outline ink: {ink!r}")
    mode = str(params.get("mode", "alpha"))
    if mode not in _OUTLINE_MODES:
        raise ValueError(f"unknown pixel outline mode: {mode!r}")
    threshold = float(params.get("threshold", 0.3))
    if mode == "alpha":
        shown = alpha if alpha is not None else color.luminance(rgb)
        silhouette = shown > np.float32(threshold)
    else:
        silhouette = _edge_magnitude(rgb, alpha) > np.float32(threshold)
    outline = _dilate(silhouette, thickness) & ~silhouette
    if not bool(outline.any()):
        return _recombine(rgb, alpha)
    out = rgb.copy()
    out[outline] = _outline_ink(ink, rgb, silhouette, alpha)
    if alpha is None:
        return _recombine(out, None)
    coverage = alpha.copy()
    coverage[outline] = np.float32(1.0)
    return _recombine(out, coverage)


film_grain._supports_rgba = True
photocopy._supports_rgba = True
fluted_glass._supports_rgba = True
slit_scan._supports_rgba = True
anaglyph_3d._supports_rgba = True
pixel_outline._supports_rgba = True
