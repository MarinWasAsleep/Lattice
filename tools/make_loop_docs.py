"""Rebuild the two animation assets of `docs/` from the README's own source photo.

`docs/07-loop-wipe.gif` is a wipe sweeping across a dithered render;
`docs/08-loop-cells.gif` walks `cell_displace.cells` from coarse to fine, the de-trame
transition. Both ride `lattice.animation.render_loop` on its **param** axis and are written by
`export_gif`: no dedicated animation axis exists (decision D9 of
`docs/grill/2026-12-01-lattice-mecaniques.md`), the generic walk over one numeric effect
parameter covers both.

The script is the asset's recipe, so a GIF can be rebuilt instead of being an orphan binary:

    .venv/bin/python tools/make_loop_docs.py

Everything is deterministic — a builtin palette, `bayer_8`, no random draw, no clock — so the
same Pillow and the same source give the same bytes. Both files stay well under 2 MB:
`WIDTH` x `HEIGHT` at `FRAMES` frames is the size that measured smallest while keeping the
motion readable.
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
from PIL import Image as PILImage

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import lattice.dither  # noqa: E402, F401  (registers the algorithms the specs name)
import lattice.effects  # noqa: E402, F401  (registers the effects the specs name)
from lattice.animation import export_gif, render_loop  # noqa: E402
from lattice.pipeline import EffectInstance, PaletteSpec, PipelineSpec  # noqa: E402
from lattice.types import RGB8, Image  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "docs" / "00-source.jpg"
WIPE = ROOT / "docs" / "07-loop-wipe.gif"
CELLS = ROOT / "docs" / "08-loop-cells.gif"

# 320x240 at 20 frames: the largest pair that stayed near 1 MB per file. A dithered frame is
# noise, and GIF's LZW cannot compress noise, so the byte count is driven by the pixel count.
WIDTH, HEIGHT = 320, 240
FRAMES = 20
FPS = 10

# One dither under both loops, so the two GIFs read as the same picture: ordered Bayer 8x8 on
# the PICO-8 palette, the combination the before/after table of the README shows.
ALGORITHM = "bayer_8"
PALETTE = "pico8"


def _source() -> Image:
    """Return docs/00-source.jpg resized to the asset size, as a float32 [0, 1] image."""
    img = PILImage.open(SOURCE).convert("RGB").resize((WIDTH, HEIGHT), PILImage.LANCZOS)
    return np.ascontiguousarray(np.asarray(img, dtype=np.float32) / 255.0)


def _spec(effect_id: str, params: dict) -> PipelineSpec:
    """Return the dithered spec carrying one effect whose parameter the loop walks."""
    return PipelineSpec(
        algorithm_id=ALGORITHM,
        palette=PaletteSpec(source="builtin", name=PALETTE),
        post_effects=[EffectInstance(effect_id, dict(params))],
    )


def wipe_frames() -> list[RGB8]:
    """Return the frames of 07: a left-to-right front fading the frame to black.

    ``progress`` runs 0 to 0.8 and back on the linear curve, so the front crosses four fifths of
    the frame at a constant speed and the loop closes without a repeated frame. 0.8 rather than
    1.0 keeps the far edge of the picture: at 1.0 the wipe has faded the whole frame to the
    colour, and a fully black frame reads as a hole in the documentation.
    """
    spec = _spec("wipe", {"angle": 0.0, "progress": 0.0, "feather": 6.0,
                          "colour": "#000000", "origin": "left"})
    return render_loop(_source(), spec, count=FRAMES, axis="param", param="wipe.progress",
                       from_value=0.0, to_value=0.8, curve="linear")


def cells_frames() -> list[RGB8]:
    """Return the frames of 08: the cell grid refining from 1 cell to 200.

    ``cells`` is the count of blocks the frame is quantised into, so 1 is the coarsest grid (one
    block: the frame slides as a whole and the trame survives) and 200 the finest (each cell is a
    couple of pixels, so the dither marks themselves are carried away). Linear, so the grid
    refines at a steady rate; the walk returns to 1 and the loop closes without a repeated frame.
    """
    spec = _spec("cell_displace", {"cells": 1, "amount_x": 18.0, "amount_y": 10.0,
                                   "blend": 1.0, "channel": "luma"})
    return render_loop(_source(), spec, count=FRAMES, axis="param", param="cell_displace.cells",
                       from_value=1.0, to_value=200.0, curve="linear")


def main() -> int:
    """Write both GIFs and report their frame count and size."""
    for frames, target, what in (
        (wipe_frames(), WIPE, "wipe.progress 0 -> 0.8 -> 0"),
        (cells_frames(), CELLS, "cell_displace.cells 1 -> 200 -> 1"),
    ):
        export_gif(frames, target, fps=FPS)
        size = target.stat().st_size
        print(f"wrote {target.relative_to(ROOT)} ({len(frames)} frames, {FPS} fps, "
              f"{size} bytes) — {what}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
