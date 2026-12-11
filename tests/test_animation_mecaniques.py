"""Decision D9 held with real loops: no new axis, the parameter walk is enough.

``docs/grill/2026-12-01-lattice-mecaniques.md`` records D9: the animation export gains no fifth
axis for the mechanics, because ``lattice.animation.render_loop`` already walks one numeric effect
parameter from A to B and back. The three loops the documentation ships are the proof, and each is
driven here through that generic axis alone:

* ``wipe.progress`` 0 -> 1, the front of the directional fade (``docs/07-loop-wipe.gif``);
* ``cell_displace.cells`` 200 -> 1, the de-trame transition: the frame's own cell grid refining
  from 200 blocks to one and back (``docs/08-loop-cells.gif``);
* ``tile_mirror.phase_x``, an **integer** parameter, so the walk is shown reaching the other
  ``ParamSpec`` kind a mechanic declares and not only the ``float`` ones.

A loop is only usable if four things hold, and each is asserted for all three: the frame count is
the one asked for, the frames are not all the same picture, the last frame differs from the first
(so playing the loop back to back never repeats a frame), and one palette is resolved for the
whole loop — the first frame's — so the colours cannot flicker. That last point is checked twice:
the frames are compared, byte for byte, with renders that pin the palette by hand, and a counting
wrapper shows the stable path resolves it once for N frames while the unstable path resolves N.

The second half is the command line. ``lattice/axes.py`` exists because ``param`` was once in the
core and missing from the CLI, whose list was a copy; the fix is one shared tuple, and
``LOOP_AXES is axes.AXES`` is what keeps it one tuple. The ``loop`` verb is then run in a
subprocess on a preset that names an ordinary effect, and the GIF it writes is opened and counted.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest
from PIL import Image as PILImage

import lattice.animation as animation
import lattice.dither  # noqa: F401  (registers the algorithms the specs name)
import lattice.effects  # noqa: F401  (registers the effects the specs name)
from lattice import axes
from lattice.animation import render_loop
from lattice.pipeline import (
    EffectInstance,
    PaletteSpec,
    PipelineSpec,
    prepare_image,
    render_with_palette,
    resolve_palette,
)
from lattice.types import RGB8, Image

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "tests" / "data" / "baseline" / "source.png"
# The wipe preset of the shipped effect folder: an ordinary effect, reached from the CLI.
WIPE_PRESET = ROOT / "presets" / "effects" / "glitch_07_wipe.json"

FRAMES = 6
"""Frames per loop, used by every parametrised case below."""

WIDTH, HEIGHT = 240, 180
"""Loop source size: wide enough that ``cells`` 200 is a per-pixel grid, not a saturated one."""

# Each effect's declared defaults, unchanged: the loop moves exactly one key of them.
WIPE_PARAMS = {"angle": 0.0, "progress": 0.0, "feather": 4.0, "colour": "#000000",
               "origin": "left"}
CELLS_PARAMS = {"cells": 200, "amount_x": 8.0, "amount_y": 6.0, "blend": 1.0, "channel": "luma"}
PHASE_PARAMS = {"tile_w": 32, "tile_h": 24, "mirror": True, "phase_x": 0, "phase_y": 0}

# One parameter per mechanic. The bounds are the walk's A and B: 0 -> 1 is wipe's full travel,
# 200 -> 1 is the finest cell grid back to the coarsest, and 0 -> 16 is a whole horizontal period
# of a 32-pixel mirrored tile.
LOOPS = (
    pytest.param("wipe.progress", 0.0, 1.0, WIPE_PARAMS, id="wipe.progress"),
    pytest.param("cell_displace.cells", 200.0, 1.0, CELLS_PARAMS, id="cell_displace.cells"),
    pytest.param("tile_mirror.phase_x", 0.0, 16.0, PHASE_PARAMS, id="tile_mirror.phase_x"),
)


def _src() -> Image:
    """Return a deterministic source: a horizontal ramp with two hard-edged blocks."""
    ramp = np.linspace(0.0, 1.0, WIDTH, dtype=np.float32)
    img = np.broadcast_to(ramp[None, :, None], (HEIGHT, WIDTH, 3)).copy()
    img[20:80, 30:100] = 0.95
    img[100:160, 120:220] = 0.05
    return np.ascontiguousarray(img, dtype=np.float32)


def _spec(param: str, params: dict) -> PipelineSpec:
    """Return a deterministic spec whose one post-effect is the effect param names."""
    return PipelineSpec(
        algorithm_id="bayer_4",
        palette=PaletteSpec(source="builtin", name="bw"),
        post_effects=[EffectInstance(param.split(".")[0], dict(params))],
    )


def _loop(src: Image, spec: PipelineSpec, param: str, start: float, end: float, *,
          count: int = FRAMES, stable: bool = True) -> list[RGB8]:
    """Render count frames varying only the effect parameter param, A -> B -> A."""
    return render_loop(src, spec, count=count, axis="param", param=param,
                       from_value=start, to_value=end, stable=stable)


def _frame_specs(src: Image, spec: PipelineSpec, param: str, start: float,
                 end: float) -> list[PipelineSpec]:
    """Return the per-frame specs the loop builds, captured through the injectable render_fn."""
    seen: list[PipelineSpec] = []

    def capture(image: Image, frame_spec: PipelineSpec) -> RGB8:
        """Record the spec of one frame and return a placeholder pixel."""
        seen.append(frame_spec)
        return np.zeros((1, 1, 3), dtype=np.uint8)

    render_loop(src, spec, count=FRAMES, axis="param", param=param,
                from_value=start, to_value=end, render_fn=capture)
    return seen


@pytest.mark.parametrize("param,start,end,params", LOOPS)
def test_param_loop_renders_the_frame_count_it_was_asked_for(
    param: str, start: float, end: float, params: dict
) -> None:
    """A loop is exactly as long as --frames asks, and every frame is a full-size RGB8."""
    src = _src()
    frames = _loop(src, _spec(param, params), param, start, end)
    assert len(frames) == FRAMES
    assert {frame.shape for frame in frames} == {(HEIGHT, WIDTH, 3)}
    assert {frame.dtype for frame in frames} == {np.dtype(np.uint8)}


@pytest.mark.parametrize("param,start,end,params", LOOPS)
def test_param_loop_is_not_a_still_picture(
    param: str, start: float, end: float, params: dict
) -> None:
    """The walk moves the picture, and its last frame differs from its first."""
    src = _src()
    frames = _loop(src, _spec(param, params), param, start, end)
    distinct = {frame.tobytes() for frame in frames}
    assert len(distinct) > 1, f"{param} rendered {len(distinct)} distinct frame"
    assert not np.array_equal(frames[0], frames[-1])


@pytest.mark.parametrize("param,start,end,params", LOOPS)
def test_param_loop_walks_its_parameter_and_leaves_the_spec_alone(
    param: str, start: float, end: float, params: dict
) -> None:
    """Frame 0 carries A, the last frame does not, and the caller's spec is untouched."""
    src = _src()
    spec = _spec(param, params)
    key = param.split(".")[1]
    values = [frame_spec.post_effects[0].params[key] for frame_spec in _frame_specs(
        src, spec, param, start, end)]
    assert values[0] == pytest.approx(start)
    assert values[-1] != pytest.approx(start)
    assert all(min(start, end) <= value <= max(start, end) for value in values)
    assert spec.post_effects[0].params[key] == params[key]


@pytest.mark.parametrize("param,start,end,params", LOOPS)
def test_param_loop_pins_the_palette_of_the_first_frame(
    param: str, start: float, end: float, params: dict
) -> None:
    """Each frame is the render whose palette was resolved once, on frame 0 (stable=True)."""
    src = _src()
    spec = _spec(param, params)
    pinned = resolve_palette(spec.palette, prepare_image(src, spec))
    expected = [render_with_palette(src, frame_spec, pinned)
                for frame_spec in _frame_specs(src, spec, param, start, end)]
    actual = _loop(src, spec, param, start, end)
    for got, want in zip(actual, expected, strict=True):
        assert np.array_equal(got, want)


def test_stable_loop_resolves_one_palette_for_n_frames(monkeypatch: pytest.MonkeyPatch) -> None:
    """stable=True calls resolve_palette once per loop; stable=False calls it once per frame."""
    calls: list[int] = []
    real = animation.resolve_palette

    def counting(spec: PaletteSpec, img: Image) -> np.ndarray:
        """Count one palette resolution and return the real one."""
        calls.append(len(calls))
        return real(spec, img)

    monkeypatch.setattr(animation, "resolve_palette", counting)
    src, spec = _src(), _spec("wipe.progress", WIPE_PARAMS)
    _loop(src, spec, "wipe.progress", 0.0, 1.0)
    assert len(calls) == 1
    calls.clear()
    _loop(src, spec, "wipe.progress", 0.0, 1.0, stable=False)
    assert len(calls) == FRAMES


def test_loop_length_follows_count() -> None:
    """Two loops of one axis at two lengths are two and eight frames long, not fixed sizes."""
    src, spec = _src(), _spec("wipe.progress", WIPE_PARAMS)
    assert len(_loop(src, spec, "wipe.progress", 0.0, 1.0, count=3)) == 3
    assert len(_loop(src, spec, "wipe.progress", 0.0, 1.0, count=8)) == 8


def test_glitch_loop_axes_is_the_one_shared_tuple() -> None:
    """The CLI advertises lattice.axes.AXES itself: a copy is the bug that lost param."""
    from lattice.modes.glitch import cli as glitch_cli

    assert glitch_cli.LOOP_AXES is axes.AXES
    assert "param" in axes.AXES


def _cli(*arguments: str) -> subprocess.CompletedProcess[str]:
    """Run ``python -m lattice <arguments>`` from the project root and return the result."""
    return subprocess.run(
        [sys.executable, "-m", "lattice", *arguments],
        capture_output=True, text=True, encoding="utf-8", timeout=300, cwd=ROOT, check=False,
        env={**os.environ, "PYTHONPATH": str(ROOT), "PYTHONIOENCODING": "utf-8"},
    )


def test_loop_verb_advertises_the_param_axis() -> None:
    """``loop --help`` offers param among the axes and documents its parameter flag."""
    completed = _cli("glitch", "loop", "--help")
    assert completed.returncode == 0
    assert "--axis {seed,offset,iterations,param}" in completed.stdout
    assert "--param PARAM" in completed.stdout


def test_loop_verb_reaches_param_and_writes_the_requested_frames(
    tmp_path: Path,
) -> None:
    """A real subprocess turns the param axis into a GIF of exactly --frames frames.

    Six frames on the linear curve, because GIF's writer folds two *consecutive* identical
    frames into one: the linear walk of six frames is 0, ⅓, ⅔, 1, ⅔, ⅓, so no two neighbours
    coincide and the file keeps all six. A symmetric odd count would put the two halves of the
    walk on the same value in the middle and lose a frame to that fold.
    """
    target = tmp_path / "wipe.gif"
    completed = _cli(
        "glitch", "loop",
        "--preset", str(WIPE_PRESET),
        "--in", str(SOURCE),
        "--out", str(target),
        "--frames", str(FRAMES),
        "--axis", "param",
        "--param", "wipe.progress",
        "--from", "0", "--to", "1", "--curve", "linear",
    )
    assert completed.returncode == 0, completed.stderr
    assert target.is_file()
    with PILImage.open(target) as written:
        assert written.format == "GIF"
        assert written.n_frames == FRAMES
        shots = []
        for index in range(written.n_frames):
            written.seek(index)
            shots.append(np.asarray(written.convert("RGB")).tobytes())
    assert len(set(shots)) >= 4, "the CLI loop wrote the same frame six times"


def test_loop_verb_refuses_the_param_axis_without_a_key(tmp_path: Path) -> None:
    """``--axis param`` alone is a usage error, which is the CLI knowing what param needs."""
    target = tmp_path / "refused.gif"
    completed = _cli(
        "glitch", "loop",
        "--preset", str(WIPE_PRESET),
        "--in", str(SOURCE),
        "--out", str(target),
        "--frames", "2",
        "--axis", "param",
    )
    assert completed.returncode == 1
    assert "--axis param needs --param <effect>.<key>" in (completed.stderr + completed.stdout)
    assert not target.exists()
