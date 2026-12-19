"""Spectral Kubelka-Munk ink mixing for Risograph overprint (pure NumPy, zero Qt import).

The model follows the classic Spectral.js approach: every sRGB colour is lifted to a
reflectance spectrum over N_BANDS wavelength bands, translucent inks are accumulated in
Kubelka-Munk K/S space, and the resulting spectrum is projected back to sRGB.

Calibration (done offline, tables embedded below):

- ``WAVELENGTHS_NM``: 16 bands from 400 to 700 nm, 20 nm step.
- ``_SPECTRAL_TO_XYZ`` (3 x N): CIE 1931 2 deg color matching functions sampled on those
  bands, weighted by the CIE D65 illuminant SPD and normalised so that a flat
  reflectance of 1 integrates to Y = 1 (D65 white).
- ``_PRIMARY_REFLECTANCE`` (N x 3): the reflectance curves of the three sRGB primaries.
  They are complementary ink-like filters (each row sums to 1, so white maps to a flat
  spectrum of 1 and every sRGB colour maps into (0, 1]) fitted so that their XYZ under
  ``_SPECTRAL_TO_XYZ`` matches the sRGB D65 primary matrix as closely as possible.
- ``_XYZ_TO_LINEAR`` = pinv(_SPECTRAL_TO_XYZ @ _PRIMARY_REFLECTANCE): because the round
  trip sRGB -> spectrum -> XYZ -> linear uses the same matrices on both sides, the
  reconstruction sRGB -> spectrum -> sRGB is exact (float precision) on the whole
  [0, 1]^3 cube, while the primaries stay physically D65/sRGB calibrated.

Kubelka-Munk: K/S = (1 - R)^2 / (2 R) per band, inverted as
R = 1 / (1 + K/S + sqrt((K/S)^2 + 2 K/S)), algebraically identical to
1 + K/S - sqrt((K/S)^2 + 2 K/S) but free of the catastrophic cancellation that the
subtractive form suffers in float32 for large K/S (very dark inks).
Stacked translucent ink layers accumulate K/S additively, so blue riso #0078BF printed
over yellow riso #FFE800 absorbs both the red and the blue bands and leaves a luminous
green (G clearly above R and B), unlike plain multiplicative RGB mixing.
"""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np

from lattice import color

N_BANDS = 16

# Sample wavelengths of the 16 spectral bands, in nm (400..700, 20 nm step).
WAVELENGTHS_NM = np.array(
[
    400.0, 420.0, 440.0, 460.0, 480.0, 500.0, 520.0, 540.0,
    560.0, 580.0, 600.0, 620.0, 640.0, 660.0, 680.0, 700.0,
],
    dtype=np.float64,
)

# CIE 1931 2 deg CMF x D65 SPD integrated on the bands, Y normalised to 1 for R = 1.
# Row 0: X, row 1: Y, row 2: Z. Shape (3, N_BANDS).
_SPECTRAL_TO_XYZ = np.array(
[
    [
        0.0022363442066761826, 0.023710168987725322, 0.06897066188108616, 0.0646977574857929,
        0.02093700110837085, 0.0010118963987181277, 0.012520537450443155, 0.0572562903455123,
        0.1122683023899403, 0.1657502105908979, 0.18054439916730808, 0.14150932380429979,
        0.07079582812494381, 0.024979248850624868, 0.006914277162474935, 0.0015361008486087485,
    ],
    [
        6.188625477594468e-05, 0.0007057648158275137, 0.004554741079777713, 0.013348918325816968,
        0.03043352043167833, 0.06670255852774598, 0.14050231689291354, 0.18809401167224082,
        0.1879006911320279, 0.1573749680389405, 0.10725241562283129, 0.06309913825191883,
        0.027660794645825326, 0.009240352819212353, 0.0025132074355799427, 0.0005547140528871048,
    ],
    [
        0.010603492437905036, 0.11391044127456071, 0.3459741717754979, 0.37136690782422804,
        0.1779667204595378, 0.0561705756023124, 0.015484936467390584, 0.004002419745226928,
        0.0007364951712712651, 0.0002984699478611722, 0.00013597770601943746, 3.146676185791228e-05,
        3.16123367380861e-06, 0.0, 0.0, 0.0,
    ],
],
    dtype=np.float64,
)

# Reflectance curves of the R, G, B sRGB primaries (columns), fitted to the sRGB D65
# primary matrix under _SPECTRAL_TO_XYZ. Rows sum to 1 (complementary filters).
# Shape (N_BANDS, 3).
_PRIMARY_REFLECTANCE = np.array(
[
    [
        0.01996702538367419, 0.01996702538367419, 0.9600659492326515,
    ],
    [
        0.01980945393913112, 0.01980945393913112, 0.9603810921217377,
    ],
    [
        0.01960860228220155, 0.01960860228220155, 0.9607827954355969,
    ],
    [
        0.03264992507764886, 0.043530370983140526, 0.9238197039392105,
    ],
    [
        0.019980896772175412, 0.30577154868497525, 0.6742475545428495,
    ],
    [
        0.019886050113841314, 0.6243090613199245, 0.3558048885662341,
    ],
    [
        0.01979654683596022, 0.8791239361678936, 0.10107951699614598,
    ],
    [
        0.0197344707027856, 0.9605310585944288, 0.0197344707027856,
    ],
    [
        0.12080242800926172, 0.8594086831167692, 0.01978888887396917,
    ],
    [
        0.3550611983697014, 0.625110672276387, 0.019828129353911556,
    ],
    [
        0.6061286947699124, 0.37398488299756194, 0.019886422232525746,
    ],
    [
        0.7790930182245869, 0.20097180410770715, 0.01993517766770602,
    ],
    [
        0.8586432393668079, 0.12138495754927658, 0.01997180308391551,
    ],
    [
        0.8851264978531678, 0.0948829845832352, 0.019990517563597092,
    ],
    [
        0.8919362157762802, 0.0880663958643265, 0.019997388359393305,
    ],
    [
        0.8931940793943208, 0.08680651935303871, 0.019999401252640582,
    ],
],
    dtype=np.float64,
)

# XYZ -> linear sRGB in the primary basis: exact inverse of _SPECTRAL_TO_XYZ @ primaries.
_XYZ_TO_LINEAR = np.linalg.pinv(_SPECTRAL_TO_XYZ @ _PRIMARY_REFLECTANCE)

_SPECTRAL_TO_XYZ_F32 = _SPECTRAL_TO_XYZ.astype(np.float32)
_PRIMARY_REFLECTANCE_F32 = _PRIMARY_REFLECTANCE.astype(np.float32)
_XYZ_TO_LINEAR_F32 = _XYZ_TO_LINEAR.astype(np.float32)

# Reflectance is kept strictly inside (0, 1]: K/S is infinite at R = 0.
_REFL_MIN = np.float32(1e-4)


def srgb_to_reflectance(rgb: np.ndarray) -> np.ndarray:
    """Map sRGB values ``(..., 3)`` in [0, 1] to a reflectance spectrum ``(..., N_BANDS)``.

    The linear-light RGB triple is mixed with the three primary reflectance curves and
    clipped into ``(_REFL_MIN, 1.0]``, so the result is always a physical reflectance.
    """
    arr = np.asarray(rgb, dtype=np.float32)
    if arr.ndim < 1 or arr.shape[-1] != 3:
        raise ValueError(f"srgb_to_reflectance expects shape (..., 3), got {arr.shape}")
    linear = color.srgb_to_linear(arr)
    refl = linear @ _PRIMARY_REFLECTANCE_F32.T
    return np.clip(refl, _REFL_MIN, np.float32(1.0)).astype(np.float32)


def reflectance_to_srgb(refl: np.ndarray) -> np.ndarray:
    """Map a reflectance spectrum ``(..., N_BANDS)`` back to sRGB ``(..., 3)`` in [0, 1].

    The spectrum is integrated to XYZ under D65, projected to linear light in the
    primary basis (which makes the sRGB -> spectrum -> sRGB round trip exact), then
    encoded with the sRGB transfer function.
    """
    arr = np.asarray(refl, dtype=np.float32)
    if arr.ndim < 1 or arr.shape[-1] != N_BANDS:
        raise ValueError(
            f"reflectance_to_srgb expects shape (..., {N_BANDS}), got {arr.shape}"
        )
    xyz = arr @ _SPECTRAL_TO_XYZ_F32.T
    linear = xyz @ _XYZ_TO_LINEAR_F32.T
    return np.clip(color.linear_to_srgb(linear), np.float32(0.0), np.float32(1.0)).astype(
        np.float32
    )


def kubelka_munk_ks(refl: np.ndarray) -> np.ndarray:
    """Return the Kubelka-Munk absorption/scattering ratio K/S = (1 - R)^2 / (2 R)."""
    r = np.clip(np.asarray(refl, dtype=np.float32), _REFL_MIN, np.float32(1.0))
    return ((np.float32(1.0) - r) ** 2 / (np.float32(2.0) * r)).astype(np.float32)


def kubelka_munk_reflectance(ks: np.ndarray) -> np.ndarray:
    """Invert K/S back to reflectance, in (0, 1].

    Uses the algebraically identical, cancellation-free form
    ``R = 1 / (1 + K/S + sqrt((K/S)^2 + 2 K/S))``: for large K/S (very dark inks) the
    classic ``1 + K/S - sqrt(...)`` subtracts two nearly equal float32 numbers and loses
    all precision, while the rationalised form stays accurate for every K/S >= 0.
    """
    k = np.asarray(ks, dtype=np.float32)
    r = np.float32(1.0) / (np.float32(1.0) + k + np.sqrt(k * k + np.float32(2.0) * k))
    return np.clip(r, _REFL_MIN, np.float32(1.0)).astype(np.float32)


# Target pixel budget per horizontal strip: bounds the peak memory of the N_BANDS-channel
# spectral temporaries to a few tens of MB even on 24 MP images.
_STRIP_PIXEL_BUDGET = 262144


def _strip_height(width: int) -> int:
    """Rows per strip so that one strip holds at most ~``_STRIP_PIXEL_BUDGET`` pixels."""
    return max(1, _STRIP_PIXEL_BUDGET // max(1, width))


def _clean_01(arr: np.ndarray) -> np.ndarray:
    """Map NaN to 0, +Inf to 1, -Inf to 0 and clip to [0, 1], without any RuntimeWarning."""
    return np.clip(np.nan_to_num(arr, nan=0.0, posinf=1.0, neginf=0.0), 0.0, 1.0)


def spectral_overprint_layers(
    canvas_rgb: np.ndarray,
    layers: Sequence[tuple[tuple[float, float, float] | np.ndarray, np.ndarray]],
) -> np.ndarray:
    """Accumulate several translucent ink layers over ``canvas_rgb`` in K/S space.

    ``canvas_rgb`` is ``(..., 3)`` in [0, 1] and ``layers`` a sequence of
    ``(ink_rgb, alpha)`` pairs, where ``alpha`` broadcasts to ``canvas_rgb.shape[:-1]``.
    The canvas is converted to a reflectance spectrum and then to K/S once, every layer
    adds ``alpha * K/S_ink`` per band (the same physical layer-after-layer semantics as
    repeated :func:`spectral_overprint` calls, but without converting back to sRGB between
    plates), and the stacked spectrum is converted back to sRGB exactly once. Pixels
    covered by no layer (all alphas 0) keep their canvas value bit-identically.

    The image is processed in horizontal strips of at most ~``_STRIP_PIXEL_BUDGET``
    pixels (``strip_h = max(1, 262144 // max(1, W))`` for an ``(H, W, 3)`` canvas), so the
    N_BANDS-channel temporaries stay a few tens of MB even on 24 MP images. Every
    operation is per-pixel, so the strip height never changes the result.

    NaN/Inf/out-of-range values in the canvas, the inks and the alphas are cleaned to
    [0, 1] silently (no RuntimeWarning).
    """
    canvas = np.asarray(canvas_rgb, dtype=np.float32)
    if canvas.ndim < 1 or canvas.shape[-1] != 3:
        raise ValueError(f"canvas_rgb expects shape (..., 3), got {canvas.shape}")
    spatial = canvas.shape[:-1]
    if len(spatial) == 0:
        rows, cols = 1, 1
    elif len(spatial) == 1:
        rows, cols = spatial[0], 1
    else:
        rows = spatial[0]
        cols = 1
        for dim in spatial[1:]:
            cols *= dim

    try:
        layer_list = list(layers)
    except TypeError as exc:
        raise ValueError(
            f"layers must be a sequence of (ink_rgb, alpha) pairs, got {layers!r}"
        ) from exc
    prepared: list[tuple[np.ndarray, np.ndarray]] = []
    for index, layer in enumerate(layer_list):
        try:
            ink_raw, alpha_raw = layer
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"layer {index} must be an (ink_rgb, alpha) pair, got {layer!r}"
            ) from exc
        ink = _clean_01(np.asarray(ink_raw, dtype=np.float32).reshape(-1))
        if ink.size != 3:
            raise ValueError(
                f"layer {index} ink_rgb must hold 3 values, "
                f"got shape {np.asarray(ink_raw).shape}"
            )
        try:
            alpha = np.broadcast_to(np.asarray(alpha_raw, dtype=np.float32), spatial)
        except ValueError as exc:
            raise ValueError(
                f"layer {index} alpha shape {np.asarray(alpha_raw).shape} "
                f"cannot broadcast to {spatial}"
            ) from exc
        ks_ink = kubelka_munk_ks(srgb_to_reflectance(ink))
        prepared.append((ks_ink, alpha.reshape(rows, cols)))

    work = canvas.reshape(rows, cols, 3)
    out = np.empty_like(work)
    strip_h = _strip_height(cols)
    for y0 in range(0, rows, strip_h):
        y1 = min(rows, y0 + strip_h)
        strip = _clean_01(work[y0:y1])
        ks = kubelka_munk_ks(srgb_to_reflectance(strip))
        any_ink = np.zeros(strip.shape[:2], dtype=bool)
        for ks_ink, alpha in prepared:
            a = _clean_01(alpha[y0:y1])
            ks += a[..., None] * ks_ink
            any_ink |= a > 0.0
        srgb = reflectance_to_srgb(kubelka_munk_reflectance(ks))
        # Pixels with no ink keep their canvas value untouched.
        out[y0:y1] = np.where(any_ink[..., None], srgb, strip)
    return out.reshape(canvas.shape).astype(np.float32)


def spectral_overprint(
    canvas_rgb: np.ndarray,
    ink_rgb: tuple[float, float, float] | np.ndarray,
    alpha: np.ndarray,
) -> np.ndarray:
    """Simulate one translucent ink layer of local opacity ``alpha`` over ``canvas_rgb``.

    ``canvas_rgb`` is ``(H, W, 3)`` (any ``(..., 3)`` works) in [0, 1], ``ink_rgb`` the
    sRGB triple of the ink in [0, 1] and ``alpha`` an ``(H, W)`` opacity map in [0, 1].
    The layer accumulates in K/S space: ``ks_mix = ks_canvas + alpha * ks_ink`` per band,
    so ``alpha = 0`` returns the canvas exactly (bit-identical), ``alpha = 1`` on white
    paper tends to the ink colour, and stacked layers (blue then yellow) mix physically.
    NaN/Inf/out-of-range values in ``canvas_rgb`` and ``alpha`` are cleaned to [0, 1]
    silently (no RuntimeWarning).
    """
    canvas = np.asarray(canvas_rgb, dtype=np.float32)
    if canvas.ndim < 1 or canvas.shape[-1] != 3:
        raise ValueError(f"canvas_rgb expects shape (..., 3), got {canvas.shape}")
    ink = np.asarray(ink_rgb, dtype=np.float32).reshape(-1)
    if ink.size != 3:
        raise ValueError(f"ink_rgb must hold 3 values, got shape {np.asarray(ink_rgb).shape}")
    try:
        a = np.broadcast_to(np.asarray(alpha, dtype=np.float32), canvas.shape[:-1])
    except ValueError as exc:
        raise ValueError(
            f"alpha shape {np.asarray(alpha).shape} cannot broadcast to {canvas.shape[:-1]}"
        ) from exc
    return spectral_overprint_layers(canvas, [(ink, a)])


__all__ = [
    "N_BANDS",
    "WAVELENGTHS_NM",
    "kubelka_munk_ks",
    "kubelka_munk_reflectance",
    "reflectance_to_srgb",
    "spectral_overprint",
    "spectral_overprint_layers",
    "srgb_to_reflectance",
]
