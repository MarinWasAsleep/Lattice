"""Lot P1.5 wiring tests: the wave-1 engines are reachable from every entry point.

Covers the wiring of the registers (the 4 procedural algorithms and the 7 editorial/riso
effects register on a plain ``import lattice.dither`` / ``import lattice.effects``),
the studio render path composing effects exactly like the pipeline and the Glitch
document (opacity, blend mode, mask), the effect picker catalogue, and the exposure
of mix_mode, ansi16/ansi256 and the new plotter modes through the MCP server, the
export writers and the dither CLI.
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PIL import Image as PILImage

import lattice.dither  # noqa: F401  (registers every algorithm)
import lattice.effects  # noqa: F401  (registers every effect)
from lattice import color, pipeline
from lattice.blend import compose_effect
from lattice.mcp_server import (
    OUTPUT_FORMATS,
    OUTPUT_SUFFIXES,
    PLOTTER_STYLE_KEYS,
    RISO_OPTION_KEYS,
    TEXT_FORMATS,
    TOOL_DEFS,
    ToolError,
    call_tool,
)
from lattice.modes.dither.cli import EXIT_OK, EXIT_USAGE
from lattice.modes.dither.cli import main as dither_cli_main
from lattice.modes.glitch.document import fit_mask
from lattice.pipeline import (
    EffectInstance,
    PaletteSpec,
    PipelineSpec,
    render,
    scale_px_params,
)
from lattice.registry import (
    get_algorithm,
    get_effect,
    list_algorithms,
    list_effects,
    resolve_params,
)
from lattice.ui.effect_picker import (
    ANALOGUE,
    DESCRIPTIONS,
    DISTORTION,
    FAMILIES,
    HALFTONE,
    OTHER,
    catalogue,
    family_of,
)
from lattice.ui.export_writers import write_riso
from lattice.ui.studio_worker import StudioRenderContext, render_studio_rgb8

ROOT = Path(__file__).resolve().parents[1]
PRESET = ROOT / "presets" / "01_gameboy.json"

NEW_ALGORITHMS = {
    "interleaved_gradient_noise": "ordered",
    "r2_sequence": "ordered",
    "simplex_noise": "ordered",
    "turing_pattern": "other",
}
NEW_EFFECTS = ("film_grain", "photocopy", "fluted_glass", "slit_scan", "anaglyph_3d",
               "pixel_outline", "riso_print")


def _gradient(height: int = 24, width: int = 32) -> np.ndarray:
    """Return a deterministic float32 RGB gradient in [0, 1]."""
    ys, xs = np.mgrid[0:height, 0:width].astype(np.float32)
    u = xs / max(1, width - 1)
    v = ys / max(1, height - 1)
    return np.ascontiguousarray(
        np.stack([0.1 + 0.8 * u, 0.1 + 0.8 * v, 0.9 - 0.7 * u * v], axis=2),
        dtype=np.float32,
    )


def _image_file(path: Path, size: tuple[int, int] = (48, 36)) -> Path:
    """Write a deterministic RGB test image and return its path."""
    rng = np.random.default_rng(7)
    array = (rng.random((size[1], size[0], 3)) * 255.0).astype(np.uint8)
    PILImage.fromarray(array, mode="RGB").save(path)
    return path


def _continuous_spec(**instance_kwargs: object) -> PipelineSpec:
    """Return a continuous-mode spec with one noise post effect."""
    return PipelineSpec(
        algorithm_id=None,
        palette=None,
        post_effects=[EffectInstance("noise", {"amount": 0.8}, **instance_kwargs)],
    )


# --- 1. Default registration -----------------------------------------------------


def test_the_four_new_algorithms_register_on_package_import() -> None:
    """The procedural modules register without any extra import."""
    for algo_id, family in NEW_ALGORITHMS.items():
        info = get_algorithm(algo_id)
        assert info.family == family, algo_id
    assert len(list_algorithms()) == 39


def test_the_seven_new_effects_register_on_package_import() -> None:
    """The editorial and riso_print modules register without any extra import."""
    for effect_id in NEW_EFFECTS:
        assert get_effect(effect_id).id == effect_id
    assert len(list_effects()) == 29


# --- 2. Studio render coherence ----------------------------------------------------


def test_context_free_studio_render_equals_the_pipeline_with_opacity_and_blend() -> None:
    """Without masks or streams the studio delegates to pipeline.render, byte for byte."""
    image = _gradient()
    spec = PipelineSpec(
        pixel_size=2,
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="bw"),
        post_effects=[EffectInstance("noise", {"amount": 0.4}, opacity=0.5,
                                     blend_mode="multiply")],
    )
    assert np.array_equal(render_studio_rgb8(image, spec), render(image, spec))
    empty = StudioRenderContext(mask_ids=(None,), streams=(), seed=spec.seed)
    assert np.array_equal(render_studio_rgb8(image, spec, context=empty), render(image, spec))


def test_studio_opacity_zero_matches_the_base_render() -> None:
    """opacity 0 is the pipeline's short-circuit: the effect contributes nothing."""
    image = _gradient()
    base = PipelineSpec(
        pixel_size=2,
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="bw"),
    )
    spec = copy.deepcopy(base)
    spec.post_effects = [EffectInstance("noise", {"amount": 0.9}, opacity=0.0,
                                        blend_mode="screen")]
    assert np.array_equal(render_studio_rgb8(image, spec), render(image, base))


def test_studio_manual_stack_composes_like_the_pipeline() -> None:
    """With streams, the studio applies compose_effect exactly as pipeline._apply_effects.

    The expected frame is built by running the pipeline's own _apply_effects on the same
    uint8-derived working image, with the stream seeds the context carries, so any
    difference in opacity, blend mode or mask handling shows up byte for byte.
    """
    image = _gradient()
    spec = _continuous_spec(opacity=0.5, blend_mode="screen")
    base_spec = copy.deepcopy(spec)
    base_spec.post_effects = []
    base = render(image, base_spec)
    work = np.ascontiguousarray(base.astype(np.float32) / np.float32(255.0), dtype=np.float32)
    # The pipeline seeds the i-th enabled post effect with seed + 1000 + i.
    streams = tuple(spec.seed + 1000 + index for index in range(len(spec.post_effects)))
    expected = color.to_rgb8(pipeline._apply_effects(work, spec.post_effects, spec.seed, 1000))
    context = StudioRenderContext(mask_ids=(None,) * len(streams), streams=streams,
                                  seed=spec.seed)
    got = render_studio_rgb8(image, spec, context=context)
    assert np.array_equal(got, expected)


def test_studio_manual_stack_with_mask_uses_compose_effect_mask_plane() -> None:
    """A mask weights the effect through compose_effect's mask_plane, like Glitch."""
    image = _gradient()
    height, width = image.shape[:2]
    plane = np.zeros((height, width), dtype=np.float32)
    plane[:, : width // 2] = 1.0
    spec = _continuous_spec(opacity=0.7, blend_mode="multiply")
    base_spec = copy.deepcopy(spec)
    base_spec.post_effects = []
    base = render(image, base_spec)
    work = np.ascontiguousarray(base.astype(np.float32) / np.float32(255.0), dtype=np.float32)
    streams = (spec.seed + 1000,)
    context = StudioRenderContext(mask_ids=("m",), masks={"m": plane}, streams=streams,
                                  seed=spec.seed)
    got = render_studio_rgb8(image, spec, context=context)

    # Hand-rolled expectation: the effect, then compose_effect with the fitted mask.
    info = get_effect("noise")
    resolved = resolve_params(info.params, spec.post_effects[0].params, strict=False)
    params = scale_px_params(info.params, resolved, 1.0)
    rng = np.random.default_rng(streams[0])
    out = np.ascontiguousarray(
        np.clip(info.fn(work, params, rng), 0.0, 1.0), dtype=np.float32
    )
    expected = color.to_rgb8(compose_effect(
        work, out, opacity=0.7, blend_mode="multiply",
        mask_plane=fit_mask(plane, work.shape[:2]),
    ))
    assert np.array_equal(got, expected)
    # The masked-away half is exactly the base render.
    assert np.array_equal(got[:, width // 2:], base[:, width // 2:])


def test_studio_mask_zeros_and_ones_bound_the_effect() -> None:
    """A zero mask leaves the base untouched; a one mask applies the effect everywhere."""
    image = _gradient()
    spec = _continuous_spec()
    base = render_studio_rgb8(
        image, spec, context=StudioRenderContext(streams=(7,), seed=spec.seed)
    )
    zeros = np.zeros(image.shape[:2], dtype=np.float32)
    ones = np.ones(image.shape[:2], dtype=np.float32)
    masked_zero = render_studio_rgb8(
        image, spec,
        context=StudioRenderContext(mask_ids=("m",), masks={"m": zeros}, streams=(7,),
                                    seed=spec.seed),
    )
    masked_ones = render_studio_rgb8(
        image, spec,
        context=StudioRenderContext(mask_ids=("m",), masks={"m": ones}, streams=(7,),
                                    seed=spec.seed),
    )
    raw = color.to_rgb8(image)
    assert np.array_equal(masked_zero, raw)
    assert np.array_equal(masked_ones, base)


def test_studio_missing_mask_is_a_clean_error() -> None:
    """A mask id the context does not carry raises ValueError naming it."""
    image = _gradient()
    spec = _continuous_spec()
    context = StudioRenderContext(mask_ids=("absent",), masks={}, streams=(1,), seed=0)
    with pytest.raises(ValueError, match="absent"):
        render_studio_rgb8(image, spec, context=context)


# --- 3. Effect picker catalogue ----------------------------------------------------


def test_catalogue_lists_29_effects_with_none_in_plugins() -> None:
    """All 29 registered effects are catalogued; none falls into the Plugins family."""
    entries = catalogue()
    assert len(entries) == 29
    assert len(entries) == len(list_effects())
    assert not any(entry.family == OTHER for entry in entries)
    for entry in entries:
        assert entry.description.strip()
        assert len(entry.description) < 100, entry.id


def test_the_seven_new_effects_are_in_their_families_with_descriptions() -> None:
    """FAMILIES declares the 7 new effects where the spec groups them."""
    assert family_of("film_grain") == ANALOGUE
    assert family_of("fluted_glass") == DISTORTION
    assert family_of("slit_scan") == DISTORTION
    assert family_of("anaglyph_3d") == DISTORTION
    assert family_of("pixel_outline") == DISTORTION
    assert family_of("riso_print") == HALFTONE
    assert family_of("photocopy") == HALFTONE
    declared = [effect_id for _family, ids in FAMILIES for effect_id in ids]
    assert sorted(declared) == sorted(info.id for info in list_effects())
    for effect_id in NEW_EFFECTS:
        description = DESCRIPTIONS[effect_id]
        assert 0 < len(description) < 95, effect_id
        assert "\u2014" not in description and "\u2013" not in description


# --- 4. MCP exposure ----------------------------------------------------------------


def test_mcp_text_and_output_formats_expose_ansi16_and_ansi256() -> None:
    """ansi16/ansi256 are text and output formats with the .ansi suffix."""
    assert {"ansi16", "ansi256"} <= TEXT_FORMATS
    assert {"ansi16", "ansi256"} <= OUTPUT_FORMATS
    assert OUTPUT_SUFFIXES["ansi16"] == ".ansi"
    assert OUTPUT_SUFFIXES["ansi256"] == ".ansi"
    render_tool = next(tool for tool in TOOL_DEFS if tool["name"] == "render")
    enum = render_tool["inputSchema"]["properties"]["format"]["enum"]
    assert "ansi16" in enum and "ansi256" in enum


def test_mcp_render_writes_ansi16_and_ansi256(tmp_path: Path) -> None:
    """render with format ansi16/ansi256 writes a .ansi file with the right SGR codes."""
    src = _image_file(tmp_path / "in.png")
    for fmt, marker in (("ansi16", "\x1b["), ("ansi256", "\x1b[48;5;")):
        out = tmp_path / f"out_{fmt}.ansi"
        result = call_tool("render", {
            "input_path": str(src),
            "output_path": str(out),
            "preset_path": str(PRESET),
            "format": fmt,
            "overrides": {"renderer": "glyph_ramp", "pixel_size": 4},
        })
        assert result["format"] == fmt
        text = out.read_text(encoding="utf-8")
        assert marker in text
        assert "\x1b[0m" in text


def test_mcp_riso_options_expose_mix_mode_and_bleed_mode() -> None:
    """RISO_OPTION_KEYS carries mix_mode and bleed_mode, validated strictly."""
    assert {"mix_mode", "bleed_mode"} <= RISO_OPTION_KEYS
    export_tool = next(tool for tool in TOOL_DEFS if tool["name"] == "export_print")
    description = export_tool["inputSchema"]["properties"]["options"]["description"]
    assert "mix_mode" in description and "frequency" in description and "levels" in description


def test_mcp_export_print_riso_with_spectral_mix_mode(tmp_path: Path) -> None:
    """export_print(kind=riso, options={mix_mode: spectral}) writes the plates."""
    src = _image_file(tmp_path / "in.png")
    out = tmp_path / "poster.pdf"
    result = call_tool("export_print", {
        "input_path": str(src),
        "output_path": str(out),
        "kind": "riso",
        "preset_path": str(PRESET),
        "options": {"mix_mode": "spectral", "bleed_mode": "mirror", "dpi": 72,
                    "max_inks": 3},
    })
    assert result["kind"] == "riso"
    assert result["plate_count"] >= 1
    assert all(Path(file).is_file() for file in result["files"])
    with pytest.raises(ToolError, match="mix_mode"):
        call_tool("export_print", {
            "input_path": str(src), "output_path": str(tmp_path / "bad.pdf"), "kind": "riso",
            "preset_path": str(PRESET), "options": {"mix_mode": "nope"},
        })


def test_mcp_plotter_style_keys_cover_the_new_modes() -> None:
    """wavy_intaglio and contour_lines parameters are accepted plotter style keys."""
    assert {"frequency", "amplitude", "threshold", "levels", "smooth"} <= PLOTTER_STYLE_KEYS


def test_mcp_export_print_plotter_wavy_intaglio_and_contour_lines(tmp_path: Path) -> None:
    """plotter_svg renders both new modes with their parameters."""
    src = _image_file(tmp_path / "in.png", (64, 48))
    for options in (
        {"mode": "wavy_intaglio", "frequency": 0.5, "amplitude": 3.0, "threshold": 0.1},
        {"mode": "contour_lines", "levels": 5, "smooth": 2},
    ):
        out = tmp_path / "plot.svg"
        result = call_tool("export_print", {
            "input_path": str(src),
            "output_path": str(out),
            "kind": "plotter_svg",
            "preset_path": str(PRESET),
            "options": options,
        })
        assert result["kind"] == "plotter_svg"
        assert result["path_count"] >= 1
        assert "<svg" in out.read_text(encoding="utf-8")
    with pytest.raises(ToolError, match="levels"):
        call_tool("export_print", {
            "input_path": str(src), "output_path": str(tmp_path / "bad.svg"),
            "kind": "plotter_svg", "preset_path": str(PRESET),
            "options": {"mode": "contour_lines", "levels": 99},
        })


# --- 5. Export writers and dither CLI ------------------------------------------------


def test_write_riso_accepts_spectral_mix_mode(tmp_path: Path) -> None:
    """write_riso forwards mix_mode to export_riso; the two previews differ."""
    rng = np.random.default_rng(3)
    array = (rng.random((24, 32, 3)) * 255.0).astype(np.uint8)
    previews = {}
    for mode in ("multiply", "spectral"):
        out = tmp_path / f"poster_{mode}.pdf"
        written = write_riso(array, out, dpi=72, mix_mode=mode)
        assert written and all(path.is_file() for path in written)
        preview = next(path for path in written if path.name.endswith("_overprint.png"))
        previews[mode] = preview.read_bytes()
    assert previews["multiply"] != previews["spectral"]
    with pytest.raises(ValueError, match="mix_mode"):
        write_riso(array, tmp_path / "bad.pdf", dpi=72, mix_mode="nope")


def _riso_preset(path: Path) -> Path:
    """Write a minimal v1 preset and return its path."""
    path.write_text(json.dumps({
        "version": 1,
        "algorithm_id": "floyd_steinberg",
        "algorithm_params": {},
        "palette": {"source": "custom",
                    "colors": ["#FFFFFF", "#FFE800", "#0078BF", "#000000"]},
    }), encoding="utf-8")
    return path


def test_cli_export_riso_mix_mode_flag(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    """export-riso --mix-mode spectral validates and renders; a bad choice exits 1."""
    img_path = _image_file(tmp_path / "in.png", (40, 24))
    preset_path = _riso_preset(tmp_path / "preset.json")
    out = tmp_path / "poster.pdf"
    code = dither_cli_main([
        "export-riso", "--preset", str(preset_path), "--in", str(img_path),
        "--out", str(out), "--dpi", "72", "--mix-mode", "spectral", "--json",
    ])
    assert code == EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True and payload["errors"] == []
    assert out.is_file()
    bad = dither_cli_main([
        "export-riso", "--preset", str(preset_path), "--in", str(img_path),
        "--out", str(tmp_path / "bad.pdf"), "--mix-mode", "nope",
    ])
    assert bad == EXIT_USAGE
