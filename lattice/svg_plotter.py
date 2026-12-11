"""Multi-layer open-path SVG export for pen plotters (Inkscape / AxiDraw / vpype).

Groups vector primitives by palette colour into Inkscape-compatible ``<g>`` layers
(``inkscape:groupmode="layer"``), emits strictly open ``<path d="M ... L ..."/>``
polylines with ``fill="none"`` and ``<circle>`` elements for single-point stipples, writes
atomically via a temporary file in the destination directory, and optionally invokes
``vpype`` via resolved absolute paths and atomic replacement when present on ``PATH``.
"""

from __future__ import annotations

import math
import os
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from lattice.plotter import PlotPath, optimize_paths, travel_distance
from lattice.types import Palette

SVG_NS = "http://www.w3.org/2000/svg"
INKSCAPE_NS = "http://www.inkscape.org/namespaces/inkscape"
VALID_UNITS = frozenset({"px", "mm", "cm", "in", "pt"})
VPYPE_BIN = "vpype"
VPYPE_TIMEOUT_SECONDS = 60
_HEX_DIGITS = frozenset("0123456789abcdef")


@dataclass(frozen=True)
class PlotterExportResult:
    """Summary of one exported plotter SVG file."""

    output: Path
    path_count: int
    layer_count: int
    point_count: int
    travel_distance: float
    vpype_applied: bool
    size: int


def _require_finite(name: str, value: float, *, strictly_positive: bool) -> float:
    """Validate that value is a finite non-bool number meeting its sign constraint."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number, got {value!r}")
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if strictly_positive and num <= 0.0:
        raise ValueError(f"{name} must be positive, got {value!r}")
    if not strictly_positive and num < 0.0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    return num


def _fmt(value: float) -> str:
    """Format one finite SVG coordinate or length cleanly without scientific notation."""
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"SVG coordinate must be finite, got {value!r}")
    rounded = round(num, 3)
    if rounded == 0.0:
        return "0"
    text = f"{rounded:.3f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _palette_hex(palette: Palette, index: int) -> str:
    """Return "#RRGGBB" for one palette row, clamped inside the palette."""
    entries = np.asarray(palette, dtype=np.float32)
    if entries.ndim != 2 or entries.shape[0] == 0 or entries.shape[1] < 3:
        raise ValueError(f"palette must have shape (K, 3), got {entries.shape}")
    clamped = min(entries.shape[0] - 1, max(0, int(index)))
    rgb = np.floor(np.clip(entries[clamped, :3], 0.0, 1.0) * 255.0 + 0.5).astype(np.intp)
    return f"#{int(rgb[0]):02X}{int(rgb[1]):02X}{int(rgb[2]):02X}"


def _normalise_hex(colour: str) -> str:
    """Validate and normalise a #rrggbb colour to uppercase #RRGGBB."""
    if not isinstance(colour, str):
        raise ValueError(f"background colour must be #rrggbb, got {colour!r}")
    digits = colour.strip().lower().lstrip("#")
    if len(digits) != 6 or not _HEX_DIGITS.issuperset(digits):
        raise ValueError(f"background colour must be #rrggbb, got {colour!r}")
    return f"#{digits.upper()}"


def _polyline_d(points: np.ndarray) -> str:
    """Return an open SVG path data string ``M x0 y0 L x1 y1 ...``."""
    parts = [f"M {_fmt(float(points[0, 0]))} {_fmt(float(points[0, 1]))}"]
    for i in range(1, points.shape[0]):
        parts.append(f"L {_fmt(float(points[i, 0]))} {_fmt(float(points[i, 1]))}")
    return " ".join(parts)


def render_plotter_svg(
    paths: Sequence[PlotPath],
    palette: Palette,
    width: float,
    height: float,
    *,
    stroke_width: float = 1.0,
    background: str | None = None,
    optimize: bool = True,
    simplify_tol: float = 0.5,
    merge_tol: float = 1.5,
    unit: str = "px",
) -> tuple[str, list[PlotPath], int]:
    """Build a multi-layer plotter SVG string and return (svg_text, final_paths, layer_count)."""
    w_val = _require_finite("width", width, strictly_positive=True)
    h_val = _require_finite("height", height, strictly_positive=True)
    sw_val = _require_finite("stroke_width", stroke_width, strictly_positive=True)
    simp_val = _require_finite("simplify_tol", simplify_tol, strictly_positive=False)
    mrg_val = _require_finite("merge_tol", merge_tol, strictly_positive=False)
    if not isinstance(optimize, bool):
        raise ValueError(f"optimize must be a bool, got {optimize!r}")
    if unit not in VALID_UNITS:
        raise ValueError(f"unit must be one of {sorted(VALID_UNITS)}, got {unit!r}")

    final_paths = (
        optimize_paths(
            paths,
            simplify_tol=simp_val,
            merge_tol=mrg_val,
            sort_nearest=True,
        )
        if optimize
        else list(paths)
    )

    w_str = _fmt(w_val)
    h_str = _fmt(h_val)
    sw_str = _fmt(sw_val)

    lines: list[str] = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        (
            f'<svg xmlns="{SVG_NS}" xmlns:inkscape="{INKSCAPE_NS}" version="1.1" '
            f'width="{w_str}{unit}" height="{h_str}{unit}" '
            f'viewBox="0 0 {w_str} {h_str}">'
        ),
    ]

    if background is not None:
        bg_hex = _normalise_hex(background)
        lines.append(
            f'  <rect x="0" y="0" width="{w_str}" height="{h_str}" fill="{bg_hex}"/>'
        )

    grouped: dict[int, list[PlotPath]] = {}
    for p in final_paths:
        grouped.setdefault(p.palette_index, []).append(p)

    layer_count = 0
    for layer_num, pidx in enumerate(sorted(grouped), start=1):
        layer_paths = grouped[pidx]
        if not layer_paths:
            continue
        layer_count += 1
        hex_colour = _palette_hex(palette, pidx)
        lines.append(
            f'  <g id="layer-{layer_num:02d}" inkscape:groupmode="layer" '
            f'inkscape:label="{hex_colour}" stroke="{hex_colour}" fill="none" '
            f'stroke-width="{sw_str}" stroke-linecap="round" stroke-linejoin="round">'
        )
        for p in layer_paths:
            if p.points.shape[0] == 1:
                cx = _fmt(float(p.points[0, 0]))
                cy = _fmt(float(p.points[0, 1]))
                r_scale = p.radius if p.radius is not None else 1.0
                r_val = max(0.25, r_scale * sw_val * 0.5)
                lines.append(f'    <circle cx="{cx}" cy="{cy}" r="{_fmt(r_val)}"/>')
            else:
                lines.append(f'    <path d="{_polyline_d(p.points)}"/>')
        lines.append("  </g>")

    lines.append("</svg>")
    return "\n".join(lines) + "\n", final_paths, layer_count


def _write_atomic(target: Path, content: str) -> None:
    """Write UTF-8 content to a temporary .partial file in target.parent then os.replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".partial",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def _run_vpype_optimize(svg_path: Path) -> bool:
    """Run ``vpype`` into a distinct temp file via resolved absolute paths, then os.replace."""
    vpype_bin = shutil.which(VPYPE_BIN)
    if vpype_bin is None:
        return False

    abs_target = svg_path.resolve()
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=abs_target.parent,
            prefix=f".{abs_target.name}.vpype.",
            suffix=".svg",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name).resolve()

        cmd = [
            vpype_bin,
            "read",
            str(abs_target),
            "linemerge",
            "linesimplify",
            "linesort",
            "write",
            str(tmp_path),
        ]
        completed = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=VPYPE_TIMEOUT_SECONDS,
            check=False,
        )
        if completed.returncode == 0 and tmp_path.is_file() and tmp_path.stat().st_size > 0:
            os.replace(tmp_path, abs_target)
            return True
    except (OSError, subprocess.SubprocessError):
        pass
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
    return False


def export_plotter_svg(
    paths: Sequence[PlotPath],
    palette: Palette,
    width: float,
    height: float,
    path: str | Path,
    *,
    stroke_width: float = 1.0,
    background: str | None = None,
    optimize: bool = True,
    simplify_tol: float = 0.5,
    merge_tol: float = 1.5,
    unit: str = "px",
    vpype_optimize: bool = False,
) -> PlotterExportResult:
    """Write a multi-layer plotter SVG atomically and optionally optimise with ``vpype``."""
    svg_text, final_paths, layer_count = render_plotter_svg(
        paths,
        palette,
        width,
        height,
        stroke_width=stroke_width,
        background=background,
        optimize=optimize,
        simplify_tol=simplify_tol,
        merge_tol=merge_tol,
        unit=unit,
    )
    output_path = Path(path)
    _write_atomic(output_path, svg_text)

    vpype_applied = _run_vpype_optimize(output_path) if vpype_optimize else False
    size = output_path.stat().st_size
    point_count = sum(int(p.points.shape[0]) for p in final_paths)
    return PlotterExportResult(
        output=output_path,
        path_count=len(final_paths),
        layer_count=layer_count,
        point_count=point_count,
        travel_distance=travel_distance(final_paths),
        vpype_applied=vpype_applied,
        size=size,
    )


__all__ = [
    "INKSCAPE_NS",
    "SVG_NS",
    "VALID_UNITS",
    "VPYPE_BIN",
    "VPYPE_TIMEOUT_SECONDS",
    "PlotterExportResult",
    "export_plotter_svg",
    "render_plotter_svg",
]
