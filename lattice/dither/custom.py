"""Custom JSON dithering matrices for error diffusion and ordered dithering."""

from __future__ import annotations

import copy
import json
import logging
import math
import os
import threading
from pathlib import Path
from typing import Literal

import numpy as np

from lattice.dither._strength import (
    ALPHA_EPS,
    alpha_of,
    lab_weights_of,
    metric_of,
    nearest_in_space,
)
from lattice.dither.error_diffusion import _diffuse, _diffuse_alpha
from lattice.dither.ordered import _ordered
from lattice.registry import (
    register_algorithm,
    register_choice_validator,
    register_dynamic_params,
)
from lattice.types import Image, Indices, Palette, ParamSpec

MatrixKind = Literal["diffusion", "ordered"]

MATRICES_DIR_ENV_VAR = "LATTICE_MATRICES_DIR"
MAX_MATRIX_FILE_BYTES = 1024 * 1024
MAX_MATRIX_SIDE = 64

_DEFAULT_DIFFUSION = "pigeon"
_DEFAULT_ORDERED = "spiral_4"

LOGGER = logging.getLogger(__name__)

_CACHE_LOCK = threading.RLock()
# Maps file path -> (mtime_ns, size, validated_spec_or_None, error_message_or_None)
_FILE_CACHE: dict[Path, tuple[int, int, dict | None, str | None]] = {}
# Tracks logged warnings by (path, mtime_ns, size, reason) so each issue logs once.
_LOGGED_WARNINGS: set[tuple[Path, int, int, str]] = set()

_BUILTIN_MATRIX_JSON: tuple[str, ...] = (
    # Diffusion matrices (3 built-in references)
    """{
  "name": "pigeon",
  "type": "diffusion",
  "divisor": 14,
  "origin": [0, 2],
  "weights": [
    [0, 0, 0, 2, 1],
    [0, 2, 2, 2, 0],
    [1, 0, 1, 0, 1]
  ]
}""",
    """{
  "name": "simple_2d",
  "type": "diffusion",
  "divisor": 2,
  "origin": [0, 0],
  "weights": [
    [0, 1],
    [1, 0]
  ]
}""",
    """{
  "name": "minimized",
  "type": "diffusion",
  "divisor": 22,
  "origin": [0, 2],
  "weights": [
    [0, 0, 0, 4, 2],
    [1, 3, 4, 3, 1],
    [0, 1, 2, 1, 0]
  ]
}""",
    # Ordered threshold matrices (3 built-in references)
    """{
  "name": "spiral_4",
  "type": "ordered",
  "matrix": [
    [0, 1, 2, 3],
    [11, 12, 13, 4],
    [10, 15, 14, 5],
    [9, 8, 7, 6]
  ]
}""",
    """{
  "name": "cross_4",
  "type": "ordered",
  "matrix": [
    [12, 4, 5, 13],
    [6, 0, 1, 7],
    [8, 2, 3, 9],
    [14, 10, 11, 15]
  ]
}""",
    """{
  "name": "diamond_4",
  "type": "ordered",
  "matrix": [
    [10, 2, 1, 3],
    [4, 11, 5, 12],
    [0, 6, 13, 7],
    [8, 14, 9, 15]
  ]
}""",
)


def clear_matrix_cache() -> None:
    """Clear the parsed matrix file cache and warning deduplication table."""
    with _CACHE_LOCK:
        _FILE_CACHE.clear()
        _LOGGED_WARNINGS.clear()


def _expand_path(path: Path | str) -> Path:
    """Expand a user path, converting RuntimeError into ValueError."""
    try:
        return Path(path).expanduser()
    except RuntimeError as exc:
        raise ValueError(f"invalid matrix path {path!r}: {exc}") from exc


def user_matrices_dir() -> Path:
    """Return the user custom matrices directory.

    Uses ``$LATTICE_MATRICES_DIR`` when set, otherwise
    ``$XDG_CONFIG_HOME/Lattice/matrices`` or ``~/.config/Lattice/matrices``.
    """
    override = os.environ.get(MATRICES_DIR_ENV_VAR, "").strip()
    if override:
        return _expand_path(override)
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return _expand_path(xdg) / "Lattice" / "matrices"
    return _expand_path("~/.config") / "Lattice" / "matrices"


def _as_finite_float(value: object, label: str) -> float:
    """Validate that value is a finite real number (excluding bool) and return float."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{label} must be a finite number, got {value!r}")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError(f"{label} overflows float range: {value!r}") from exc
    if not math.isfinite(number):
        raise ValueError(f"{label} must be finite, got {value!r}")
    return number


def _parse_2d_numbers(raw: object, field_name: str) -> list[list[float]]:
    """Validate and convert a non-empty rectangular 2D list of finite numbers."""
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"{field_name!r} must be a non-empty 2D array")
    if len(raw) > MAX_MATRIX_SIDE:
        raise ValueError(
            f"{field_name!r} height {len(raw)} exceeds maximum {MAX_MATRIX_SIDE}"
        )
    rows: list[list[float]] = []
    expected_width: int | None = None
    for r_idx, row in enumerate(raw):
        if not isinstance(row, list) or not row:
            raise ValueError(f"{field_name}[{r_idx}] must be a non-empty list")
        if len(row) > MAX_MATRIX_SIDE:
            raise ValueError(
                f"{field_name}[{r_idx}] width {len(row)} exceeds maximum {MAX_MATRIX_SIDE}"
            )
        if expected_width is None:
            expected_width = len(row)
        elif len(row) != expected_width:
            raise ValueError(
                f"{field_name}[{r_idx}] has width {len(row)}, expected {expected_width}"
            )
        rows.append(
            [
                _as_finite_float(val, f"{field_name}[{r_idx}][{c_idx}]")
                for c_idx, val in enumerate(row)
            ]
        )
    return rows


def _validate_diffusion(data: dict, name: str) -> dict:
    """Validate a parsed diffusion matrix dictionary and return its normalised form."""
    weights = _parse_2d_numbers(data.get("weights"), "weights")
    height = len(weights)
    width = len(weights[0])

    raw_origin = data.get("origin")
    if not isinstance(raw_origin, list | tuple) or len(raw_origin) != 2:
        raise ValueError("'origin' must be a [row, col] pair of integers")
    orow, ocol = raw_origin
    if (
        isinstance(orow, bool)
        or isinstance(ocol, bool)
        or not (isinstance(orow, int) and isinstance(ocol, int))
    ):
        raise ValueError(f"'origin' coordinates must be integers, got {raw_origin!r}")
    if not (0 <= orow < height and 0 <= ocol < width):
        raise ValueError(
            f"'origin' [{orow}, {ocol}] is outside weights shape ({height}, {width})"
        )

    for r_idx in range(height):
        for c_idx in range(width):
            weight = weights[r_idx][c_idx]
            if weight < 0.0:
                raise ValueError(
                    f"negative diffusion weight {weight} at [{r_idx}, {c_idx}]"
                )
            if (r_idx < orow or (r_idx == orow and c_idx <= ocol)) and weight != 0.0:
                raise ValueError(
                    f"non-zero causal weight {weight} at [{r_idx}, {c_idx}] "
                    f"at or before origin [{orow}, {ocol}]"
                )

    total = float(sum(val for row in weights for val in row))
    if not math.isfinite(total) or total <= 0.0:
        raise ValueError(f"sum of diffusion weights must be > 0, got {total!r}")

    raw_divisor = data.get("divisor")
    if raw_divisor is None:
        divisor = total
    else:
        divisor = _as_finite_float(raw_divisor, "divisor")
        if divisor <= 0.0:
            raise ValueError(f"'divisor' must be > 0, got {divisor!r}")
        if total / divisor > 1.0 + 1e-6:
            raise ValueError(
                f"sum of diffusion weights ({total}) exceeds divisor ({divisor})"
            )

    return {
        "name": name,
        "type": "diffusion",
        "divisor": divisor,
        "origin": [orow, ocol],
        "weights": weights,
    }


def _validate_ordered(data: dict, name: str) -> dict:
    """Validate a parsed ordered threshold matrix dictionary and return its normalised form."""
    matrix = _parse_2d_numbers(data.get("matrix"), "matrix")
    result: dict = {
        "name": name,
        "type": "ordered",
        "matrix": matrix,
    }
    raw_scale = data.get("scale")
    if raw_scale is not None:
        scale = _as_finite_float(raw_scale, "scale")
        if scale <= 0.0:
            raise ValueError(f"'scale' must be > 0, got {scale!r}")
        result["scale"] = scale
    return result


def load_matrix_json(text: str, *, default_name: str = "custom") -> dict:
    """Parse and strictly validate a custom dithering matrix JSON string."""
    if not isinstance(text, str):
        raise ValueError("matrix JSON input must be a string")
    if len(text) > MAX_MATRIX_FILE_BYTES:
        raise ValueError(
            f"matrix JSON exceeds {MAX_MATRIX_FILE_BYTES} characters ({len(text)})"
        )
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, RecursionError, OverflowError, ValueError) as exc:
        raise ValueError(f"invalid matrix JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("matrix JSON root must be an object")

    raw_name = data.get("name")
    if raw_name is None:
        name = default_name
    elif isinstance(raw_name, str) and raw_name.strip():
        name = raw_name.strip()
    else:
        raise ValueError(f"'name' must be a non-empty string, got {raw_name!r}")

    kind = data.get("type")
    if kind == "diffusion":
        return _validate_diffusion(data, name)
    if kind == "ordered":
        return _validate_ordered(data, name)
    raise ValueError(f"unknown matrix type: {kind!r} (expected 'diffusion' or 'ordered')")


def load_matrix_file(path: Path | str) -> dict:
    """Read, parse and validate a custom dithering matrix JSON file."""
    file_path = _expand_path(path)
    st = file_path.stat()
    if st.st_size > MAX_MATRIX_FILE_BYTES:
        raise ValueError(
            f"matrix file {file_path} exceeds {MAX_MATRIX_FILE_BYTES} bytes ({st.st_size} bytes)"
        )
    text = file_path.read_text(encoding="utf-8")
    return load_matrix_json(text, default_name=file_path.stem)


def _load_builtins() -> dict[MatrixKind, dict[str, dict]]:
    """Parse and index the embedded reference matrices by kind and name."""
    grouped: dict[MatrixKind, dict[str, dict]] = {"diffusion": {}, "ordered": {}}
    for text in _BUILTIN_MATRIX_JSON:
        spec = load_matrix_json(text)
        kind: MatrixKind = spec["type"]
        grouped[kind][spec["name"]] = spec
    return grouped


_BUILTINS: dict[MatrixKind, dict[str, dict]] = _load_builtins()


def _log_once(path: Path, mtime_ns: int, size: int, tag: str, message: str, *args: object) -> None:
    """Log a warning once for a given (path, mtime_ns, size, tag) signature."""
    key = (path, mtime_ns, size, tag)
    if key not in _LOGGED_WARNINGS:
        _LOGGED_WARNINGS.add(key)
        LOGGER.warning(message, *args)


def _evict_path_warnings(path: Path) -> None:
    """Remove previously logged warning keys for path after its stat signature changes."""
    stale = {entry for entry in _LOGGED_WARNINGS if entry[0] == path}
    _LOGGED_WARNINGS.difference_update(stale)


def _cached_read_matrix_file(path: Path) -> tuple[dict | None, str | None, int, int]:
    """Return (spec, error, mtime_ns, size) for path using the (path, mtime_ns, size) cache."""
    st = path.stat()
    mtime_ns, size = st.st_mtime_ns, st.st_size
    with _CACHE_LOCK:
        cached = _FILE_CACHE.get(path)
        if cached is not None and cached[0] == mtime_ns and cached[1] == size:
            return cached[2], cached[3], mtime_ns, size
        _evict_path_warnings(path)
        try:
            if size > MAX_MATRIX_FILE_BYTES:
                raise ValueError(
                    f"matrix file {path} exceeds {MAX_MATRIX_FILE_BYTES} bytes ({size} bytes)"
                )
            text = path.read_text(encoding="utf-8")
            spec = load_matrix_json(text, default_name=path.stem)
        except Exception as exc:
            err = str(exc)
            _FILE_CACHE[path] = (mtime_ns, size, None, err)
            return None, err, mtime_ns, size
        _FILE_CACHE[path] = (mtime_ns, size, spec, None)
        return spec, None, mtime_ns, size


def list_available_matrices(kind: MatrixKind) -> dict[str, dict]:
    """Return built-in matrices of kind merged with valid ``*.json`` files from user dir.

    Built-in names are protected and cannot be overwritten by user files.
    Invalid files and naming conflicts are skipped with a deduplicated warning
    and never raise out of this function.
    """
    if kind not in ("diffusion", "ordered"):
        raise ValueError(f"unknown matrix kind: {kind!r}")
    merged: dict[str, dict] = {
        name: copy.deepcopy(spec) for name, spec in _BUILTINS[kind].items()
    }
    try:
        user_dir = user_matrices_dir()
        if not user_dir.is_dir():
            return merged
        candidates = sorted(user_dir.glob("*.json"))
    except Exception as exc:
        LOGGER.warning("Unable to scan custom matrices directory: %s", exc)
        return merged

    for path in candidates:
        try:
            if not path.is_file():
                continue
            spec, err, mtime_ns, size = _cached_read_matrix_file(path)
        except Exception as exc:
            with _CACHE_LOCK:
                _log_once(
                    path, -1, -1, "stat", "Skipping unreadable custom matrix %s: %s", path, exc
                )
            continue
        if err is not None or spec is None:
            with _CACHE_LOCK:
                _log_once(
                    path,
                    mtime_ns,
                    size,
                    "invalid",
                    "Skipping invalid custom matrix %s: %s",
                    path,
                    err,
                )
            continue
        if spec["type"] != kind:
            continue
        name = spec["name"]
        if name in _BUILTINS[kind]:
            with _CACHE_LOCK:
                _log_once(
                    path,
                    mtime_ns,
                    size,
                    f"builtin:{name}",
                    "Ignoring custom matrix %s: name %r conflicts with a built-in matrix",
                    path,
                    name,
                )
            continue
        if name in merged:
            with _CACHE_LOCK:
                _log_once(
                    path,
                    mtime_ns,
                    size,
                    f"duplicate:{name}",
                    "Ignoring custom matrix %s: duplicate matrix name %r",
                    path,
                    name,
                )
            continue
        merged[name] = copy.deepcopy(spec)
    return merged


def compile_diffusion_matrix(spec: dict) -> tuple[np.ndarray, np.ndarray]:
    """Convert a validated diffusion matrix spec into (offsets, weights) arrays for _diffuse."""
    orow, ocol = spec["origin"]
    divisor = float(spec["divisor"])
    entries: list[tuple[int, int, float]] = []
    for r_idx, row in enumerate(spec["weights"]):
        for c_idx, weight in enumerate(row):
            if weight != 0.0:
                entries.append((c_idx - ocol, r_idx - orow, float(weight) / divisor))
    if not entries:
        return np.empty((0, 2), dtype=np.int64), np.empty((0,), dtype=np.float32)
    offsets = np.array([(dx, dy) for dx, dy, _ in entries], dtype=np.int64)
    weights = np.array([w for _, _, w in entries], dtype=np.float32)
    return offsets, weights


def normalize_ordered_matrix(spec: dict) -> np.ndarray:
    """Convert a validated ordered matrix spec into a float32 threshold array in [0, 1)."""
    arr = np.asarray(spec["matrix"], dtype=np.float64)
    upper = float(np.nextafter(np.float32(1.0), np.float32(0.0)))
    scale = spec.get("scale")
    if scale is not None:
        scaled = np.clip(arr / float(scale), 0.0, upper)
        return np.ascontiguousarray(scaled, dtype=np.float32)

    min_v = float(arr.min())
    max_v = float(arr.max())
    all_int = bool(np.all(arr == np.floor(arr)))
    if min_v >= 0.0 and max_v < 1.0 and not all_int:
        return np.ascontiguousarray(arr, dtype=np.float32)
    if max_v == min_v:
        return np.full(arr.shape, 0.5, dtype=np.float32)
    if all_int:
        levels = (max_v - min_v) + 1.0
        thresholds = (arr - min_v + 0.5) / levels
        return np.ascontiguousarray(np.clip(thresholds, 0.0, upper), dtype=np.float32)
    normalised = (arr - min_v) / (max_v - min_v)
    return np.ascontiguousarray(np.clip(normalised, 0.0, upper), dtype=np.float32)


def _resolve_matrix(value: object, kind: MatrixKind) -> dict:
    """Resolve a matrix name or direct ``.json`` path into a validated spec of kind."""
    if not isinstance(value, str | Path):
        raise ValueError(f"invalid {kind} matrix selector: {value!r}")
    raw = str(value)
    available = list_available_matrices(kind)
    if raw in available:
        return available[raw]
    if raw.lower().endswith(".json"):
        candidate = _expand_path(raw)
        if not candidate.is_file():
            raise ValueError(f"matrix file not found: {raw!r}")
        spec, err, _, _ = _cached_read_matrix_file(candidate)
        if err is not None or spec is None:
            raise ValueError(err or f"invalid matrix file: {raw!r}")
        if spec["type"] != kind:
            raise ValueError(
                f"matrix file {raw!r} has type {spec['type']!r}, expected {kind!r}"
            )
        return copy.deepcopy(spec)
    raise ValueError(f"unknown {kind} matrix: {raw!r}")


def _is_valid_matrix_choice(value: object, kind: MatrixKind) -> bool:
    """Return True when value names an available matrix of kind or an existing ``.json`` file."""
    if not isinstance(value, str | Path):
        return False
    raw = str(value)
    if raw in list_available_matrices(kind):
        return True
    if not raw.lower().endswith(".json"):
        return False
    candidate = _expand_path(raw)
    if not candidate.is_file():
        raise ValueError(f"matrix file not found: {raw!r}")
    return True


_BUILTIN_DIFFUSION_PARAMS: tuple[ParamSpec, ...] = (
    ParamSpec(
        "matrix", "Matrix", "choice", _DEFAULT_DIFFUSION, choices=tuple(_BUILTINS["diffusion"])
    ),
    ParamSpec("serpentine", "Serpentine", "bool", True),
    ParamSpec("strength", "Strength", "float", 1.0, 0.0, 1.0, 0.05),
)

_BUILTIN_ORDERED_PARAMS: tuple[ParamSpec, ...] = (
    ParamSpec("matrix", "Matrix", "choice", _DEFAULT_ORDERED, choices=tuple(_BUILTINS["ordered"])),
    ParamSpec("spread", "Spread", "float", 1.0, 0.0, 2.0, 0.05),
    ParamSpec("strength", "Strength", "float", 1.0, 0.0, 1.0, 0.05),
)


def _diffusion_params() -> tuple[ParamSpec, ...]:
    """Return the live parameter specification tuple for custom_diffusion."""
    choices = tuple(list_available_matrices("diffusion"))
    return (
        ParamSpec("matrix", "Matrix", "choice", _DEFAULT_DIFFUSION, choices=choices),
        ParamSpec("serpentine", "Serpentine", "bool", True),
        ParamSpec("strength", "Strength", "float", 1.0, 0.0, 1.0, 0.05),
    )


def _ordered_params() -> tuple[ParamSpec, ...]:
    """Return the live parameter specification tuple for custom_ordered."""
    choices = tuple(list_available_matrices("ordered"))
    return (
        ParamSpec("matrix", "Matrix", "choice", _DEFAULT_ORDERED, choices=choices),
        ParamSpec("spread", "Spread", "float", 1.0, 0.0, 2.0, 0.05),
        ParamSpec("strength", "Strength", "float", 1.0, 0.0, 1.0, 0.05),
    )


@register_algorithm(
    "custom_diffusion", "Custom Diffusion", "error_diffusion", _BUILTIN_DIFFUSION_PARAMS
)
def custom_diffusion(img: Image, palette: Palette, params: dict) -> Indices:
    """Dither img using a custom JSON error-diffusion matrix."""
    spec = _resolve_matrix(params.get("matrix", _DEFAULT_DIFFUSION), "diffusion")
    offsets, weights = compile_diffusion_matrix(spec)
    work = np.ascontiguousarray(img, dtype=np.float32)
    pal = np.ascontiguousarray(palette, dtype=np.float32)
    alpha = alpha_of(params, work.shape[:2])
    kl, kc, kh = lab_weights_of(params)
    if alpha is not None:
        return _diffuse_alpha(
            work,
            pal,
            offsets,
            weights,
            bool(params.get("serpentine", True)),
            float(params.get("strength", 1.0)),
            metric_of(params),
            alpha,
            kl,
            kc,
            kh,
        )
    return _diffuse(
        work,
        pal,
        offsets,
        weights,
        bool(params.get("serpentine", True)),
        float(params.get("strength", 1.0)),
        metric_of(params),
        kl,
        kc,
        kh,
    )


@register_algorithm("custom_ordered", "Custom Ordered", "ordered", _BUILTIN_ORDERED_PARAMS)
def custom_ordered(img: Image, palette: Palette, params: dict) -> Indices:
    """Dither img using a custom JSON ordered threshold matrix."""
    spec = _resolve_matrix(params.get("matrix", _DEFAULT_ORDERED), "ordered")
    thresholds = normalize_ordered_matrix(spec)
    spread = float(params.get("spread", 1.0))
    strength = float(params.get("strength", 1.0))
    code = metric_of(params)
    weights = lab_weights_of(params)
    work = np.ascontiguousarray(img, dtype=np.float32)
    pal = np.ascontiguousarray(palette, dtype=np.float32)
    if strength <= 0.0:
        indices = nearest_in_space(work, pal, code, weights)
    else:
        indices = _ordered(work, pal, thresholds, spread, 1, strength, code, weights)
    alpha = alpha_of(params, work.shape[:2])
    if alpha is not None:
        indices[alpha <= ALPHA_EPS] = 0
    return indices


register_dynamic_params("custom_diffusion", _diffusion_params)
register_dynamic_params("custom_ordered", _ordered_params)
register_choice_validator(
    "matrix",
    "Matrix",
    _DEFAULT_DIFFUSION,
    lambda value: _is_valid_matrix_choice(value, "diffusion"),
)
register_choice_validator(
    "matrix",
    "Matrix",
    _DEFAULT_ORDERED,
    lambda value: _is_valid_matrix_choice(value, "ordered"),
)
