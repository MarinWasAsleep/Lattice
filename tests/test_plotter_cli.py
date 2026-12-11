"""Tests for the ``dither export-plotter`` CLI verb (multi-layer open-path SVG)."""

from __future__ import annotations

import json
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np
import pytest
from PIL import Image as PILImage

import lattice.dither  # noqa: F401  (registers every algorithm)
import lattice.effects  # noqa: F401  (registers every effect)
import lattice.svg_plotter as svg_plotter
from lattice.modes.dither.cli import (
    EXIT_INPUT,
    EXIT_OK,
    EXIT_USAGE,
)
from lattice.modes.dither.cli import (
    main as dither_cli_main,
)

ROOT = Path(__file__).resolve().parents[1]
SVG_NS = "http://www.w3.org/2000/svg"
INKSCAPE_NS = "http://www.inkscape.org/namespaces/inkscape"


def _write_preset(path: Path, mode: str = "stipple", line_width: float = 1.0) -> Path:
    """Write a minimal v3 plotter preset with a black and white custom palette."""
    preset = {
        "app": "dither",
        "effects": [],
        "fonts": {},
        "masks": {},
        "meta": {
            "author": "Lattice test",
            "created": "2026-01-01",
            "description": "plotter CLI fixture",
            "name": "plotter_cli",
            "tags": ["plotter"],
            "thumbnail": "",
        },
        "output": {"dpi": None, "scale": 1, "width": None},
        "palette": {
            "colors": ["#000000", "#FFFFFF"],
            "extract": {},
            "locked": False,
            "name": "bw",
            "order": None,
            "source": "custom",
        },
        "pipeline": {
            "algorithm": "floyd_steinberg",
            "auto_levels": False,
            "brightness": 0.0,
            "color_metric": "srgb",
            "contrast": 0.0,
            "fit_palette": False,
            "gamma": 1.0,
            "max_side": None,
            "params": {},
            "pixel_size": 4,
            "pre_blur": 0.0,
            "saturation": 0.0,
        },
        "renderer": {"name": "plotter", "style": {"mode": mode, "line_width": line_width}},
        "seed": 0,
        "version": 3,
    }
    path.write_text(json.dumps(preset), encoding="utf-8")
    return path


def _write_image(path: Path, size: int = 64) -> Path:
    """Write a greyscale horizontal ramp with enough ink and gradient for every mode."""
    ramp = np.linspace(0, 255, size).astype(np.uint8)
    row = np.tile(ramp[None, :], (size, 1))
    array = np.stack([row, row, row], axis=-1)
    PILImage.fromarray(array, mode="RGB").save(path)
    return path


def _run(preset: Path, image: Path, out: Path, *extra: str) -> int:
    """Run export-plotter through the dither CLI with --json."""
    return dither_cli_main(
        [
            "export-plotter",
            "--preset",
            str(preset),
            "--in",
            str(image),
            "--out",
            str(out),
            "--json",
            "--max-side",
            "64",
            *extra,
        ]
    )


def _layers(root: ET.Element) -> list[ET.Element]:
    """Return the direct <g> children of the SVG root."""
    return [element for element in root if element.tag == f"{{{SVG_NS}}}g"]


def _layer_attribute(layer: ET.Element, name: str) -> str | None:
    """Return one inkscape-prefixed attribute of a layer."""
    return layer.get(f"{{{INKSCAPE_NS}}}{name}")


@pytest.mark.parametrize("mode", ("stipple", "flow_field", "hatching"))
def test_export_plotter_writes_valid_multilayer_svg(
    mode: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each mode writes parseable SVG layers with fill=none and a clean JSON summary."""
    preset = _write_preset(tmp_path / "preset.json", mode)
    image = _write_image(tmp_path / "in.png")
    out = tmp_path / f"{mode}.svg"

    code = _run(preset, image, out, "--mode", mode, "--iterations", "3", "--seed", "5")
    assert code == EXIT_OK
    payload = json.loads(capsys.readouterr().out)

    assert payload["ok"] is True
    assert payload["files"] == [str(out)]
    assert payload["errors"] == []
    assert payload["path_count"] > 0
    assert payload["layer_count"] >= 1
    assert payload["point_count"] >= payload["path_count"]
    assert payload["travel_distance"] >= 0.0
    assert payload["vpype_applied"] is False
    assert payload["size"] == out.stat().st_size

    assert out.is_file()
    root = ET.parse(out).getroot()
    assert root.tag == f"{{{SVG_NS}}}svg"
    layers = _layers(root)
    assert len(layers) == payload["layer_count"]
    for layer in layers:
        assert _layer_attribute(layer, "groupmode") == "layer"
        assert layer.get("fill") == "none"
        assert layer.get("stroke", "").startswith("#")
        assert _layer_attribute(layer, "label") == layer.get("stroke")

    paths = list(root.iter(f"{{{SVG_NS}}}path"))
    circles = list(root.iter(f"{{{SVG_NS}}}circle"))
    assert paths or circles
    for path in paths:
        assert path.get("d", "").startswith("M ")
        assert "Z" not in path.get("d", "")
    if mode == "stipple":
        assert circles
        assert not paths
    else:
        assert paths
        assert not circles


def test_export_plotter_json_payload_has_exact_keys(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--json returns exactly the documented keys and JSON-serialisable values."""
    preset = _write_preset(tmp_path / "preset.json", "stipple")
    image = _write_image(tmp_path / "in.png")
    out = tmp_path / "stipple.svg"

    code = _run(preset, image, out, "--iterations", "2")
    assert code == EXIT_OK
    payload = json.loads(capsys.readouterr().out)

    assert set(payload) == {
        "ok",
        "files",
        "path_count",
        "layer_count",
        "point_count",
        "travel_distance",
        "vpype_applied",
        "size",
        "errors",
    }
    assert isinstance(payload["path_count"], int)
    assert isinstance(payload["layer_count"], int)
    assert isinstance(payload["point_count"], int)
    assert isinstance(payload["travel_distance"], float)
    assert isinstance(payload["size"], int)


def test_export_plotter_tsp_connects_stipples(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--tsp emits one polyline per palette colour instead of single-point circles."""
    preset = _write_preset(tmp_path / "preset.json", "stipple")
    image = _write_image(tmp_path / "in.png")
    out = tmp_path / "tsp.svg"

    code = _run(preset, image, out, "--tsp", "--iterations", "2")
    assert code == EXIT_OK
    payload = json.loads(capsys.readouterr().out)

    assert payload["ok"] is True
    assert 1 <= payload["path_count"] <= 2
    assert payload["point_count"] > payload["path_count"]

    root = ET.parse(out).getroot()
    paths = list(root.iter(f"{{{SVG_NS}}}path"))
    circles = list(root.iter(f"{{{SVG_NS}}}circle"))
    assert paths
    assert not circles


def test_export_plotter_no_optimize_keeps_generated_paths(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--no-optimize still writes a valid SVG and reports a full summary."""
    preset = _write_preset(tmp_path / "preset.json", "hatching")
    image = _write_image(tmp_path / "in.png")
    out = tmp_path / "raw.svg"

    code = _run(preset, image, out, "--no-optimize")
    assert code == EXIT_OK
    payload = json.loads(capsys.readouterr().out)

    assert payload["ok"] is True
    assert payload["path_count"] > 0
    ET.parse(out)


def test_export_plotter_unit_background_and_preset_style_defaults(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--unit and --background apply, and mode/line-width default to the preset style."""
    preset = _write_preset(tmp_path / "preset.json", "hatching", line_width=2.5)
    image = _write_image(tmp_path / "in.png")
    out = tmp_path / "mm.svg"

    code = _run(
        preset,
        image,
        out,
        "--unit",
        "mm",
        "--background",
        "#FFFFFF",
    )
    assert code == EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True

    root = ET.parse(out).getroot()
    assert root.get("width", "").endswith("mm")
    assert root.get("height", "").endswith("mm")
    rects = list(root.iter(f"{{{SVG_NS}}}rect"))
    assert [rect.get("fill") for rect in rects] == ["#FFFFFF"]

    layers = _layers(root)
    assert layers
    assert {layer.get("stroke-width") for layer in layers} == {"2.5"}
    assert not list(root.iter(f"{{{SVG_NS}}}circle"))
    assert list(root.iter(f"{{{SVG_NS}}}path"))


def test_export_plotter_vpype_missing_reports_not_applied(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """--vpype degrades cleanly to vpype_applied=False when the binary is absent."""
    monkeypatch.setattr(svg_plotter.shutil, "which", lambda _name: None)
    preset = _write_preset(tmp_path / "preset.json", "stipple")
    image = _write_image(tmp_path / "in.png")
    out = tmp_path / "vpype.svg"

    code = _run(preset, image, out, "--vpype", "--iterations", "2")
    assert code == EXIT_OK
    payload = json.loads(capsys.readouterr().out)

    assert payload["ok"] is True
    assert payload["vpype_applied"] is False
    assert out.is_file()


@pytest.mark.parametrize(
    "extra",
    [
        ("--unit", "furlong"),
        ("--background", "ZZZZZZ"),
        ("--background", "#FFF"),
        ("--simplify-tol", "-1"),
        ("--merge-tol", "nan"),
        ("--mode", "bogus"),
        ("--line-width", "0"),
        ("--density", "-1"),
        ("--iterations", "-1"),
    ],
)
def test_export_plotter_rejects_invalid_options_before_input(
    extra: tuple[str, str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Invalid options return EXIT_USAGE even when the preset and input do not exist."""
    code = dither_cli_main(
        [
            "export-plotter",
            "--preset",
            str(tmp_path / "missing.json"),
            "--in",
            str(tmp_path / "missing.png"),
            "--out",
            str(tmp_path / "out.svg"),
            "--json",
            *extra,
        ]
    )
    assert code == EXIT_USAGE
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert payload["files"] == []
    assert payload["errors"]


def test_export_plotter_missing_input_returns_exit_input(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A valid preset with a missing image fails with EXIT_INPUT, not a traceback."""
    preset = _write_preset(tmp_path / "preset.json", "stipple")
    code = dither_cli_main(
        [
            "export-plotter",
            "--preset",
            str(preset),
            "--in",
            str(tmp_path / "missing.png"),
            "--out",
            str(tmp_path / "out.svg"),
            "--json",
        ]
    )
    assert code == EXIT_INPUT
    captured = capsys.readouterr()
    assert "Traceback" not in captured.err
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    assert "input not found" in payload["errors"][0]


def test_plotter_cli_imports_without_qt() -> None:
    """Subprocess check proving the plotter export stack never imports PySide6/Qt."""
    snippet = (
        f"import sys; sys.path.insert(0, {str(ROOT)!r}); "
        "import lattice.modes.dither.cli; "
        "import lattice.svg_plotter; "
        "import lattice.renderers.plotter; "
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
