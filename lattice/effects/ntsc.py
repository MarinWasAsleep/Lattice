"""NTSC / VHS effect: a full RGB→YIQ→noise→demodulate signal-emulation chain (CONTRACT §16).

Artefacts emerge from the composite signal rather than from an overlay: snow and
sharpening act on the luma of the YIQ signal before demodulation, and the bandwidth
limit runs along the scan lines. Every distortion is a no-op at its neutral value,
so the whole chain is the identity when all parameters sit at their defaults.

Every size (smear, chroma bleed, bandwidth span, sharpening radius) is a fraction of the
image width, so a downscaled preview shows the same look as the full-resolution export.
The output is not clipped: the pipeline clips after each effect, and clipping here would
cancel the overshoot of the `ringing` filter and of the sharpening.
"""

from __future__ import annotations

import math

import numpy as np

from lattice.color import premultiply
from lattice.registry import register_effect
from lattice.types import Image, ParamSpec

# Colour under a (nearly) transparent pixel is dropped at the final unpremultiply.
_ALPHA_EPS = 1e-4

# NTSC YIQ encoding (FCC matrices). Y is unsigned in [0, 1]; I and Q are signed.
_YIQ = np.array(
    [[0.299, 0.587, 0.114], [0.596, -0.274, -0.322], [0.211, -0.523, 0.312]],
    dtype=np.float32,
)
_RGB_FROM_YIQ = np.array(
    [[1.0, 0.956, 0.621], [1.0, -0.272, -0.647], [1.0, -1.106, 1.703]],
    dtype=np.float32,
)
# Tape speed scales `bandwidth` (1 = no loss), so it is the one factor of the bandwidth span.
_TAPE_BANDWIDTH = {"sp": 1.0, "lp": 0.86, "ep": 0.68}
_RINGING = ("butterworth", "constant_k")
_TAPE_SPEEDS = ("sp", "lp", "ep")
_BUTTERWORTH_ORDER = 2
# Size constants, all as a fraction of the image width.
_BANDWIDTH_SPAN = 0.1  # the low-pass spans (1 - bandwidth) * this * width pixels
_CHROMA_SIGMA = 1.0 / 50.0  # chroma_lowpass 1.0: horizontal chroma blur sigma
_CHROMA_HOLD = 1.0 / 25.0  # chroma_lowpass 1.0: chroma sample-and-hold block
_SMEAR_SIGMA = 1.0 / 120.0  # luma_smear 1.0: luma blur sigma
_SHARPEN_SIGMA = 1.0 / 320.0  # sharpening: radius of the peaking circuit
_SHARPEN_GAIN = 3.0  # sharpening 1.0: unsharp-mask gain
# The stochastic stages, each of which draws from its own child generator.
_STAGES: tuple[str, ...] = ("chroma_phase", "luma_noise", "composite", "snow", "tracking")

# Labels are keys of the shared UI catalogue, which this card does not own, so no
# NTSC-specific key can be added here (E1): each label is the catalogue key that
# names its control most nearly, LABEL_NOTES records the honest reading, no two
# parameters share a label, and a catalogue-owning card must add dedicated keys.
_PARAMS = (
    # Seed drives every stochastic stage, but active_when is an AND of conditions, so it
    # cannot say "any noise > 0": snow is the one noise of the four-slider simple mode.
    ParamSpec("seed", "Seed", "int", 0, 0, 2**31 - 1, 1, active_when=(("snow", ">", 0.0),)),
    ParamSpec("chroma_lowpass", "Pre-blur", "float", 0.0, 0.0, 1.0, 0.02),
    ParamSpec("chroma_phase_noise", "Corruptions", "float", 0.0, 0.0, 1.0, 0.02),
    ParamSpec("luma_smear", "Radius", "float", 0.0, 0.0, 1.0, 0.02),
    ParamSpec("luma_noise", "Intensity", "float", 0.0, 0.0, 1.0, 0.02),
    ParamSpec("composite_noise", "Level", "float", 0.0, 0.0, 1.0, 0.02),
    ParamSpec("bandwidth", "Resolution", "float", 1.0, 0.0, 1.0, 0.02),
    # Acts when the bandwidth is limited; tape_speed lp/ep also limits it at bandwidth 1.
    ParamSpec("ringing", "Threshold", "choice", "butterworth", choices=_RINGING,
              active_when=(("bandwidth", "<", 1.0),)),
    ParamSpec("head_switching", "Scale", "float", 0.0, 0.0, 1.0, 0.02),
    ParamSpec("band_height", "Thickness", "float", 0.02, 0.0, 0.25, 0.005,
              active_when=(("head_switching", ">", 0.0),)),
    ParamSpec("tracking_noise", "Spread", "float", 0.0, 0.0, 1.0, 0.02),
    ParamSpec("snow", "Amount", "float", 0.0, 0.0, 1.0, 0.02),
    ParamSpec("sharpening", "Strength", "float", 0.0, 0.0, 1.0, 0.02),
    ParamSpec("tape_speed", "Quality", "choice", "sp", choices=_TAPE_SPEEDS),
)

# What each label really names, in the user's terms.
LABEL_NOTES: dict[str, str] = {
    "seed": "the noise seed, mixed into the pipeline generator",
    "chroma_lowpass": "a low-pass pre-blur of the chroma planes",
    "chroma_phase_noise": "the amount of chroma phase corruption",
    "luma_smear": "the horizontal smear radius of the luma",
    "luma_noise": "the intensity of the luma noise",
    "composite_noise": "the level of noise on the whole composite signal",
    "bandwidth": "the horizontal resolution left by the bandwidth limit",
    "ringing": "the sharpness of the bandwidth cutoff, i.e. how hard it rings",
    "head_switching": "the scale of the bottom-band displacement (1 = half the width)",
    "band_height": "the thickness of the displaced bottom band",
    "tracking_noise": "the spread of the per-line horizontal jitter",
    "snow": "the amount of monochrome snow",
    "sharpening": "the strength of the luma edge enhancement",
    "tape_speed": "the recording quality: sp, lp or ep",
}

# The simple mode exposes exactly four parameters; everything else is behind the
# advanced toggle. Both tuples are derived from _PARAMS, never duplicated.
_SIMPLE_IDS: tuple[str, ...] = ("bandwidth", "chroma_lowpass", "snow", "head_switching")
MODES: tuple[str, ...] = ("simple", "advanced")
_BY_ID: dict[str, ParamSpec] = {spec.id: spec for spec in _PARAMS}


def params_for_mode(mode: str) -> tuple[ParamSpec, ...]:
    """Return the parameters a UI exposes in mode: four in simple, all in advanced."""
    if mode == "advanced":
        return _PARAMS
    if mode == "simple":
        return tuple(_BY_ID[param_id] for param_id in _SIMPLE_IDS)
    raise ValueError(f"unknown NTSC mode {mode!r}, expected one of {MODES}")


SIMPLE_PARAMS = params_for_mode("simple")
SIMPLE_PARAM_IDS = tuple(spec.id for spec in SIMPLE_PARAMS)

# Six named presets, each a set of non-neutral parameters on top of the defaults.
PRESETS: dict[str, dict] = {
    "Clean Broadcast": {"bandwidth": 0.7, "chroma_lowpass": 0.2, "luma_noise": 0.05},
    "Vintage TV": {"bandwidth": 0.55, "chroma_lowpass": 0.45, "chroma_phase_noise": 0.35},
    "VHS Home": {"tape_speed": "ep", "luma_smear": 0.45, "luma_noise": 0.2, "tracking_noise": 0.7},
    "Static": {"snow": 0.6, "composite_noise": 0.35},
    "Glitch Tape": {
        "head_switching": 0.6,
        "band_height": 0.2,
        "tracking_noise": 0.9,
        "chroma_phase_noise": 0.5,
    },
    "Retro": {"sharpening": 0.7, "chroma_lowpass": 0.35, "luma_noise": 0.12},
}
PRESET_NAMES = tuple(PRESETS)


def preset(name: str) -> dict:
    """Return the parameter overrides of one named preset."""
    if name not in PRESETS:
        raise KeyError(f"unknown NTSC preset: {name!r}")
    return dict(PRESETS[name])


def _copy(img: Image) -> Image:
    """Return a contiguous float32 copy of img, clipped to [0, 1]."""
    out = np.asarray(img, dtype=np.float32)
    return np.clip(out, 0.0, 1.0, out=np.array(out, order="C", copy=True))


def _generator(params: dict, rng: np.random.Generator) -> np.random.Generator:
    """Return the root noise source: `seed` offsets the pipeline rng, so both drive it."""
    return np.random.default_rng([int(params.get("seed", 0)), int(rng.integers(0, 2**32))])


def _stage_rngs(root: np.random.Generator) -> dict[str, np.random.Generator]:
    """Return one child generator per stochastic stage; all seeds are drawn up front."""
    seeds = root.integers(0, 2**32, size=len(_STAGES))
    return {
        name: np.random.default_rng([int(seed), index])
        for index, (name, seed) in enumerate(zip(_STAGES, seeds, strict=True))
    }


def _yiq(rgb: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return the Y, I and Q planes of a float32 RGB image."""
    h, w, _ = rgb.shape
    stacked = rgb.reshape(-1, 3) @ _YIQ.T
    y, i, q = stacked[:, 0].reshape(h, w), stacked[:, 1].reshape(h, w), stacked[:, 2].reshape(h, w)
    return y, i, q


def _rgb(yi: tuple[np.ndarray, np.ndarray, np.ndarray]) -> np.ndarray:
    """Demodulate Y, I, Q planes back into a float32 RGB image, left unclipped (see module doc)."""
    y, i, q = yi
    h, w = y.shape
    stacked = np.stack((y, i, q), axis=-1).reshape(-1, 3)
    rgb = stacked @ _RGB_FROM_YIQ.T
    return rgb.reshape(h, w, 3).astype(np.float32)


def _row_filter(plane: np.ndarray, response, reach: float) -> np.ndarray:
    """Filter every row with a zero-phase frequency response, edge samples replicated.

    `response` maps frequencies in cycles per pixel to a gain; `reach` is the pixel extent
    of the impulse response, used as padding so the FFT wrap-around stays out of the image.
    """
    width = plane.shape[1]
    pad = max(1, int(math.ceil(reach)))
    padded = np.pad(plane, ((0, 0), (pad, pad)), mode="edge")
    length = padded.shape[1]
    gain = np.asarray(response(np.fft.rfftfreq(length)), dtype=np.float32)
    out = np.fft.irfft(np.fft.rfft(padded, axis=1) * gain, n=length, axis=1)
    return out[:, pad : pad + width].astype(np.float32)


def _gaussian_blur_rows(plane: np.ndarray, sigma: float) -> np.ndarray:
    """Blur every row with a gaussian of the given sigma in pixels; sigma <= 0 is a no-op."""
    if not sigma > 0.0:
        return plane
    return _row_filter(plane, lambda f: np.exp(-2.0 * (math.pi * sigma * f) ** 2), 4.0 * sigma)


def _chroma_lowpass(i: np.ndarray, q: np.ndarray, amount: float) -> tuple[np.ndarray, np.ndarray]:
    """Bleed and subsample the chroma planes along the scan lines; amount 0 is the identity."""
    if amount <= 0.0:
        return i, q
    width = i.shape[1]
    i = _gaussian_blur_rows(i, amount * _CHROMA_SIGMA * width)
    q = _gaussian_blur_rows(q, amount * _CHROMA_SIGMA * width)
    factor = max(1, int(round(amount * _CHROMA_HOLD * width)))
    if factor > 1:
        i, q = _subsample(i, factor), _subsample(q, factor)
    return i, q


def _subsample(plane: np.ndarray, factor: int) -> np.ndarray:
    """Hold-sample subsample: block-average factor columns, then replicate each."""
    _, width = plane.shape
    if factor <= 1 or width < 2:
        return plane
    out = np.empty_like(plane)
    for x0 in range(0, width, factor):
        x1 = min(width, x0 + factor)
        out[:, x0:x1] = plane[:, x0:x1].mean(axis=1)[:, None]
    return out.astype(np.float32)


def _phase_noise(
    i: np.ndarray, q: np.ndarray, amount: float, rng: np.random.Generator
) -> tuple[np.ndarray, np.ndarray]:
    """Rotate the chroma phasor by a seeded random angle per horizontal strip."""
    if amount <= 0.0:
        return i, q
    height = i.shape[0]
    strips = max(1, min(height, 8))
    angles = rng.uniform(-1.0, 1.0, size=strips).astype(np.float32) * np.float32(amount * math.pi)
    cut = np.linspace(0, height, strips + 1, dtype=int)
    i_out, q_out = i.copy(), q.copy()
    for n in range(strips):
        rows = slice(cut[n], cut[n + 1])
        cos, sin = np.float32(math.cos(float(angles[n]))), np.float32(math.sin(float(angles[n])))
        ia, qa = i[rows], q[rows]
        i_out[rows], q_out[rows] = ia * cos - qa * sin, ia * sin + qa * cos
    return i_out, q_out


def _luma_smear(y: np.ndarray, amount: float) -> np.ndarray:
    """Horizontally smear the luminance plane with a 1-D gaussian (no floor on the size)."""
    return _gaussian_blur_rows(y, amount * _SMEAR_SIGMA * y.shape[1])


def _bandwidth_filter(
    planes: tuple[np.ndarray, np.ndarray, np.ndarray],
    bw: float,
    ringing: str,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Limit the horizontal bandwidth of Y, I and Q along the scan lines.

    The cutoff is one cycle per `span` pixels, `span` growing linearly as bw drops from 1
    (no loss, span 0) to 0 (span = _BANDWIDTH_SPAN * width). `constant_k` is the brick
    wall (strongest Gibbs lobes); `butterworth` is the gentler maximally flat filter.
    """
    if bw >= 1.0:
        return planes
    span = max((1.0 - bw) * _BANDWIDTH_SPAN * planes[0].shape[1], 1e-3)
    cutoff = 1.0 / span
    if ringing == "constant_k":
        def response(f: np.ndarray) -> np.ndarray:
            return (f <= cutoff).astype(np.float64)
    else:
        def response(f: np.ndarray) -> np.ndarray:
            return 1.0 / np.sqrt(1.0 + (f / cutoff) ** (2 * _BUTTERWORTH_ORDER))
    reach = 4.0 * span
    return tuple(_row_filter(p, response, reach) for p in planes)  # type: ignore[return-value]


def _head_switching(
    planes: tuple[np.ndarray, np.ndarray, np.ndarray],
    amount: float,
    band_height: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Displace the bottom band along the scan lines, the shift growing into the band."""
    if amount <= 0.0 or band_height <= 0.0:
        return planes
    height, width = planes[0].shape
    rows = min(height, max(1, int(round(band_height * height))))
    base = min(float(amount), 1.0) * width * 0.5  # never a whole width: that is the identity
    shifts = [int(round(base * (index + 1) / rows)) for index in range(rows)]
    out = []
    for plane in planes:
        shifted = plane.copy()
        for index, shift in enumerate(shifts):
            if shift:
                row = height - rows + index
                shifted[row] = np.roll(plane[row], shift)
        out.append(shifted)
    return tuple(out)  # type: ignore[return-value]


def _tracking_noise(
    planes: tuple[np.ndarray, np.ndarray, np.ndarray],
    amount: float,
    rng: np.random.Generator,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Jitter each scan line horizontally by a seeded per-line shift."""
    if amount <= 0.0:
        return planes
    height, width = planes[0].shape
    max_shift = min(max(1, int(round(amount * width * 0.25))), max(1, width // 2))
    shifts = rng.integers(-max_shift, max_shift + 1, size=height).astype(np.intp)
    result = []
    for plane in planes:
        shifted = plane.copy()
        for row in np.nonzero(shifts)[0]:
            shifted[row] = np.roll(plane[row], int(shifts[row]))
        result.append(shifted)
    return tuple(result)  # type: ignore[return-value]


def _snow(
    y: np.ndarray, amount: float, rng: np.random.Generator, alpha: np.ndarray | None = None
) -> np.ndarray:
    """Inject monochrome white noise into the luminance signal before demodulation.

    With an alpha plane the delta is weighted by the coverage, so dividing the
    premultiplied colour back by alpha cannot amplify the snow at semi-transparent
    edges: the visible noise stays bounded by its nominal amount everywhere.
    """
    if amount <= 0.0:
        return y
    delta = rng.standard_normal(y.shape).astype(np.float32) * np.float32(amount * 0.5)
    if alpha is not None:
        delta *= np.clip(alpha, 0.0, 1.0)
    return y + delta


def _sharpen(y: np.ndarray, amount: float, alpha: np.ndarray | None = None) -> np.ndarray:
    """Sharpen the luminance signal horizontally, like a VCR peaking circuit.

    With an alpha plane the blurred reference is renormalised by the blurred coverage
    and weighted back by the coverage, so the sharpening compares like with like. A
    plain blur of premultiplied luma would pull the edge toward the void; divided back
    by alpha, the edge of a grey subject would collapse instead of being sharpened.
    """
    if amount <= 0.0:
        return y
    sigma = max(_SHARPEN_SIGMA * y.shape[1], 0.5)
    blurred = _gaussian_blur_rows(y, sigma)
    if alpha is not None:
        blurred_alpha = _gaussian_blur_rows(alpha, sigma)
        reference = np.where(
            blurred_alpha > _ALPHA_EPS, blurred / np.maximum(blurred_alpha, _ALPHA_EPS), 0.0
        ) * np.clip(alpha, 0.0, 1.0)
    else:
        reference = blurred
    return y + np.float32(amount * _SHARPEN_GAIN) * (y - reference)


def _add_noise(
    y: np.ndarray,
    amount: float,
    rng: np.random.Generator,
    alpha: np.ndarray | None = None,
) -> np.ndarray:
    """Add gaussian luminance noise scaled by amount, weighted by alpha when given."""
    if amount <= 0.0:
        return y
    delta = rng.standard_normal(y.shape).astype(np.float32) * np.float32(amount * 0.25)
    if alpha is not None:
        delta *= np.clip(alpha, 0.0, 1.0)
    return y + delta


def _composite_noise(
    planes: tuple[np.ndarray, np.ndarray, np.ndarray],
    amount: float,
    rng: np.random.Generator,
    alpha: np.ndarray | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Add gaussian noise to every YIQ plane (the composite signal), weighted by alpha."""
    if amount <= 0.0:
        return planes
    scale = np.float32(amount * 0.25)
    noisy = []
    for plane in planes:
        delta = rng.standard_normal(plane.shape).astype(np.float32) * scale
        if alpha is not None:
            delta *= np.clip(alpha, 0.0, 1.0)
        noisy.append(plane + delta)
    return tuple(noisy)  # type: ignore[return-value]


# A light, visible VHS look for an effect added from the UI.
_STARTER = {
    "bandwidth": 0.7,
    "chroma_lowpass": 0.35,
    "luma_smear": 0.2,
    "luma_noise": 0.06,
    "snow": 0.03,
    "tracking_noise": 0.04,
    "head_switching": 0.3,
    "band_height": 0.05,
}


def _chain(
    y: np.ndarray,
    i: np.ndarray,
    q: np.ndarray,
    alpha: np.ndarray | None,
    params: dict,
    streams: dict[str, np.random.Generator],
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray | None]:
    """Run the signal chain on Y, I, Q and, when given, transport the alpha plane.

    The alpha rides along the spatial stages only (luma smear, bandwidth limit, head
    switching, tracking jitter) with the same filters and the same per-line shifts, so
    it never picks up snow or chroma noise: alpha == 0 stays clean and no black/white
    halo can appear once the premultiplied colour is divided back by it.
    """
    i, q = _chroma_lowpass(i, q, float(params["chroma_lowpass"]))
    i, q = _phase_noise(i, q, float(params["chroma_phase_noise"]), streams["chroma_phase"])
    y = _luma_smear(y, float(params["luma_smear"]))
    if alpha is not None:
        alpha = _luma_smear(alpha, float(params["luma_smear"]))
    bw = float(params["bandwidth"]) * _TAPE_BANDWIDTH[str(params["tape_speed"])]
    planes = (y, i, q) if alpha is None else (y, i, q, alpha)
    planes = _bandwidth_filter(planes, bw, str(params["ringing"]))
    y, i, q = planes[0], planes[1], planes[2]
    if alpha is not None:
        alpha = planes[3]
    y = _add_noise(y, float(params["luma_noise"]), streams["luma_noise"], alpha)
    y, i, q = _composite_noise(
        (y, i, q), float(params["composite_noise"]), streams["composite"], alpha
    )
    y = _snow(y, float(params["snow"]), streams["snow"], alpha)
    moved = (y, i, q) if alpha is None else (y, i, q, alpha)
    moved = _head_switching(moved, float(params["head_switching"]), float(params["band_height"]))
    moved = _tracking_noise(moved, float(params["tracking_noise"]), streams["tracking"])
    y, i, q = moved[0], moved[1], moved[2]
    if alpha is not None:
        alpha = moved[3]
    y = _sharpen(y, float(params["sharpening"]), alpha)
    return y, i, q, alpha


def _unpremultiply_rgb(rgb_pre: np.ndarray, alpha: np.ndarray) -> Image:
    """Divide a premultiplied RGB frame by its transported alpha, safely.

    Pixels with alpha <= _ALPHA_EPS become (0, 0, 0, 0); the others get their colour
    back clipped to [0, 1], so noise in the signal domain can never surface as a
    black or white halo in the transparent void.
    """
    a = np.clip(np.nan_to_num(alpha, nan=0.0), 0.0, 1.0).astype(np.float32)
    visible = a > _ALPHA_EPS
    rgb = np.zeros(rgb_pre.shape[:2] + (3,), dtype=np.float32)
    c_pre = np.nan_to_num(rgb_pre, nan=0.0, posinf=0.0, neginf=0.0)
    rgb[visible] = np.clip(c_pre[visible] / a[visible, None], 0.0, 1.0)
    out_alpha = np.where(visible, a, np.float32(0.0)).astype(np.float32)
    return np.ascontiguousarray(
        np.concatenate([rgb, out_alpha[:, :, None]], axis=2), dtype=np.float32
    )


@register_effect("ntsc", "NTSC / VHS", _PARAMS, starter=_STARTER)
def ntsc(img: Image, params: dict, rng: np.random.Generator) -> Image:
    """Emulate an NTSC / VHS composite signal chain and return the demodulated RGB.

    On an (H, W, 4) frame the chain runs on the premultiplied colour and the alpha is
    filtered/jittered coherently with it; the result is unpremultiplied safely, so the
    void keeps alpha == 0 with no snow and the edges show no halo.
    """
    source = _copy(img)
    streams = _stage_rngs(_generator(params, rng))
    if source.ndim == 3 and source.shape[2] == 4:
        pre = premultiply(source)
        y, i, q = _yiq(pre[:, :, :3])
        y, i, q, alpha = _chain(y, i, q, pre[:, :, 3], params, streams)
        assert alpha is not None
        return _unpremultiply_rgb(_rgb((y, i, q)), alpha)
    y, i, q = _yiq(source)
    y, i, q, _ = _chain(y, i, q, None, params, streams)
    return _rgb((y, i, q))


ntsc._supports_rgba = True
