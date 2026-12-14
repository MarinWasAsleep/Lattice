"""The PixelRenderer: the 1.0 apply_palette + upscale_nearest pair as a CellRenderer."""

from __future__ import annotations

import numpy as np
from PIL import Image as PILImage

from lattice import color
from lattice.cell import CellGrid, CellRenderer, RenderStyle, register_renderer
from lattice.types import Palette

_PIXEL = "pixel"
# A cell below this coverage is a hole: its colour is zeroed before the frame is built.
_HIDDEN_ALPHA = 1e-4


class PixelRenderer:
    """Draw each cell as a solid square of its palette colour (name "pixel")."""

    name = _PIXEL

    def cell_aspect(self) -> float:
        """Return 1.0: one cell is one pixel wide and one pixel tall."""
        return 1.0

    def subgrid(self) -> tuple[int, int]:
        """Return (1, 1): pixels carry no sub-points."""
        return (1, 1)

    def consumes(self) -> frozenset[str]:
        """Return {"index"}: only the palette index per cell is drawn."""
        return frozenset({"index"})

    def render(self, grid: CellGrid, palette: Palette, style: RenderStyle) -> PILImage.Image:
        """Reproduce the 1.0 apply_palette + upscale_nearest pair exactly."""
        frame = self.render_frame(grid, palette, style)
        if color.is_rgba(frame):
            return color.to_pil_rgba(color.to_rgba8(frame))
        return color.to_pil(color.to_rgb8(frame))

    def render_frame(self, grid: CellGrid, palette: Palette, style: RenderStyle) -> np.ndarray:
        """Return the unrounded frame: palette colours repeated by cell_w and cell_h.

        With a per-cell alpha plane the frame is (H, W, 4) float32, and the colour hidden
        under a cell below 1e-4 coverage is zeroed so it can never bleed on a downsample.
        """
        work = color.apply_palette(grid.index, palette)
        if grid.alpha is None:
            if grid.cell_h > 1:
                work = np.repeat(work, grid.cell_h, axis=0)
            if grid.cell_w > 1:
                work = np.repeat(work, grid.cell_w, axis=1)
            return np.ascontiguousarray(work, dtype=np.float32)
        alpha = np.asarray(grid.alpha, dtype=np.float32)
        if grid.cell_h > 1:
            work = np.repeat(work, grid.cell_h, axis=0)
            alpha = np.repeat(alpha, grid.cell_h, axis=0)
        if grid.cell_w > 1:
            work = np.repeat(work, grid.cell_w, axis=1)
            alpha = np.repeat(alpha, grid.cell_w, axis=1)
        hidden = alpha <= _HIDDEN_ALPHA
        work[hidden] = 0.0
        frame = np.concatenate([work, alpha[:, :, None]], axis=2)
        return np.ascontiguousarray(frame, dtype=np.float32)


def register_pixel_renderer() -> CellRenderer:
    """Register the PixelRenderer under "pixel" and return it."""
    return register_renderer(PixelRenderer())
