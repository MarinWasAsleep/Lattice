"""Text export of a CellGrid from the renderer's ``layout()``: txt, ansi and html (§11, P3).

One placement per cell is the premise of every format: a renderer whose layout does not place
exactly ``cols * rows`` boxes has no cell grid to print, so this module raises instead of
producing a misleading file. ``.txt`` is UTF-8, cells separated by one space, one ``\\n`` per
row. ``.ansi`` sets each cell's background then foreground and ends every line with a bare
SGR reset: truecolor by default, plus xterm-256 and ANSI 16 colour modes. ``.html`` is a
standalone page whose ``<pre>`` carries the same grid, with the glyph text escaped.
Strings only: this module never writes a file (the caller does).
"""

from __future__ import annotations

import html
import re
from functools import lru_cache

from lattice.cell import CellGrid, CellRenderer, RenderStyle
from lattice.svg import Glyph, _digits, _placements
from lattice.types import Palette

FORMATS = ("txt", "ansi", "html")
COLOR_MODES = ("truecolor", "256", "16")
_ANSI_ALIASES = {"ansi16": "16", "ansi256": "256"}
_DEFAULT_COLOR_MODE = object()
BLANK = "\u00b7"  # the token written for a cell whose glyph is whitespace (E1, §11)
_RESET = "\x1b[0m"
_WHITESPACE = re.compile(r"[\t\r\n]+")

# The 16 standard VGA/xterm-16 colours: black, red, green, yellow, blue, magenta, cyan,
# silver, then their bright counterparts.
_ANSI16_TABLE: tuple[tuple[int, int, int], ...] = (
    (0, 0, 0), (128, 0, 0), (0, 128, 0), (128, 128, 0),
    (0, 0, 128), (128, 0, 128), (0, 128, 128), (192, 192, 192),
    (128, 128, 128), (255, 0, 0), (0, 255, 0), (255, 255, 0),
    (0, 0, 255), (255, 0, 255), (0, 255, 255), (255, 255, 255),
)
_XTERM_LEVELS: tuple[int, ...] = (0, 95, 135, 175, 215, 255)
_XTERM256_TABLE: tuple[tuple[int, int, int, int], ...] = tuple(
    [
        (
            _XTERM_LEVELS[ri],
            _XTERM_LEVELS[gi],
            _XTERM_LEVELS[bi],
            16 + 36 * ri + 6 * gi + bi,
        )
        for ri in range(6)
        for gi in range(6)
        for bi in range(6)
    ]
    + [(8 + 10 * step, 8 + 10 * step, 8 + 10 * step, 232 + step) for step in range(24)]
)


def render_text(
    grid: CellGrid,
    palette: Palette,
    renderer: CellRenderer,
    style: RenderStyle | None = None,
    *,
    fmt: str = "txt",
    color_mode: str | object = _DEFAULT_COLOR_MODE,
) -> str:
    """Return grid printed in fmt ("txt", "ansi" or "html"), one token per cell.

    fmt is case-sensitive; any other value raises ValueError naming it. For ANSI output,
    color_mode picks "truecolor", "256" or "16"; the aliases fmt="ansi256" and fmt="ansi16"
    select the matching mode too, and reject an explicit incompatible color_mode. A renderer
    without a layout, or whose layout does not place exactly cols * rows glyphs, raises
    ValueError naming the renderer and the format (§11: no misleading text export is written).
    """
    if fmt in _ANSI_ALIASES:
        alias_mode = _ANSI_ALIASES[fmt]
        if color_mode is not _DEFAULT_COLOR_MODE and color_mode != alias_mode:
            raise ValueError(
                f"fmt {fmt!r} selects ANSI colour mode {alias_mode!r}, "
                f"incompatible with color_mode {color_mode!r}"
            )
        color_mode = alias_mode
        fmt = "ansi"
    elif color_mode is _DEFAULT_COLOR_MODE:
        color_mode = "truecolor"
    if color_mode not in COLOR_MODES:
        raise ValueError(
            f"unknown ANSI colour mode {color_mode!r}; expected one of {COLOR_MODES}"
        )
    if fmt not in FORMATS:
        raise ValueError(f"unknown text format {fmt!r}; expected one of {FORMATS}")
    style = RenderStyle(options={}) if style is None else style
    placements = _placements(grid, palette, renderer, style)
    cells = _cell_rows(placements, grid, renderer, fmt)
    if fmt == "ansi":
        return _ansi(cells, str(color_mode))
    if fmt == "html":
        return _html(cells, grid)
    return _txt(cells)


def _cell_rows(
    placements: list[Glyph] | None, grid: CellGrid, renderer: CellRenderer, fmt: str
) -> list[list[Glyph]]:
    """Return the placements as rows of cells, refusing a layout that is not one per cell.

    A grid renderer omits the cells its ``grid.alpha`` hides, so a layout with fewer
    glyphs than cells is still a cell grid when every glyph sits exactly on a distinct
    cell: the omitted cells are then filled with a blank token on transparent paper.
    A flowing renderer (``text`` lays out a paragraph, not a grid) is always refused, and
    so is any layout that does not map onto the cells.
    """
    name = getattr(renderer, "name", type(renderer).__name__)
    if placements is None:
        raise ValueError(f"renderer {name!r} has no layout() and cannot export {fmt!r}")
    expected = grid.cols * grid.rows
    if len(placements) == expected:
        return [[placements[row * grid.cols + col] for col in range(grid.cols)]
                for row in range(grid.rows)]
    cells = _grid_cells(placements, grid, name)
    if cells is None:
        raise ValueError(
            f"renderer {name!r} cannot export {fmt!r}: its layout places "
            f"{len(placements)} glyphs for {expected} cells"
        )
    return cells


def _grid_cells(
    placements: list[Glyph], grid: CellGrid, name: str
) -> list[list[Glyph]] | None:
    """Return one glyph per cell from an on-grid layout with holes, or None when it is not one.

    ``text`` is refused outright: its paragraph is not a cell grid at all, even when its
    glyph count happens to fit. Every other renderer is accepted when each glyph's box
    starts exactly on a distinct cell of the grid; the cells it omits are holes and get a
    space on transparent paper.
    """
    if name == "text" or grid.cell_w <= 0 or grid.cell_h <= 0:
        return None
    cells: list[list[Glyph | None]] = [[None] * grid.cols for _ in range(grid.rows)]
    for glyph in placements:
        at = _aligned_cell(glyph, grid)
        if at is None or cells[at[0]][at[1]] is not None:
            return None
        cells[at[0]][at[1]] = glyph
    return [
        [cell if cell is not None else _blank(grid, row, col)
         for col, cell in enumerate(line)]
        for row, line in enumerate(cells)
    ]


def _aligned_cell(glyph: Glyph, grid: CellGrid) -> tuple[int, int] | None:
    """Return the (row, col) cell a glyph box starts on, or None when it is not aligned."""
    x, y = glyph.x, glyph.y
    size = glyph.size
    if size is not None and 0.0 < size < grid.cell_h:
        x -= (grid.cell_w - size) / 2.0
        y -= (grid.cell_h - size) / 2.0
    col = int(round(x / grid.cell_w))
    row = int(round(y / grid.cell_h))
    if not (0 <= row < grid.rows and 0 <= col < grid.cols):
        return None
    if abs(x - col * grid.cell_w) > 0.5 or abs(y - row * grid.cell_h) > 0.5:
        return None
    return row, col


def _blank(grid: CellGrid, row: int, col: int) -> Glyph:
    """Return the empty cell of a hole: a space on transparent paper and ink."""
    return Glyph(
        " ",
        float(col * grid.cell_w),
        float(row * grid.cell_h),
        float(grid.cell_w),
        float(grid.cell_h),
        "transparent",
        "transparent",
    )


def _token(glyph: Glyph) -> str:
    """Return one glyph's text token: never blank, so every cell stays exactly one token.

    A renderer may place a space (a blank glyph, a white cell); space-separated, such a token
    would vanish and shift the row's columns. A whitespace glyph is therefore written as a
    middle dot (E1, §11): the grid keeps ``cols * rows`` tokens over ``rows`` lines, and the
    dot reads as the empty cell.
    """
    token = _WHITESPACE.sub(" ", glyph.character)
    return BLANK if not token.strip() else token


def _txt(cells: list[list[Glyph]]) -> str:
    """Return the cells space-separated, one newline-terminated line per row."""
    return "".join(" ".join(_token(glyph) for glyph in row) + "\n" for row in cells)


def _rgb(colour: str | None) -> tuple[int, int, int] | None:
    """Return the (r, g, b) bytes of a colour, or None when it paints nothing."""
    digits = _digits(colour)
    if digits is None:
        return None
    return (int(digits[0:2], 16), int(digits[2:4], 16), int(digits[4:6], 16))


def _ansi(cells: list[list[Glyph]], color_mode: str = "truecolor") -> str:
    """Return the cells as SGR coloured characters, one reset-terminated line per row."""
    lines: list[str] = []
    for row in cells:
        parts: list[str] = []
        coloured = False
        for glyph in row:
            sequence = _sgr(glyph, color_mode)
            if sequence:
                parts.append(sequence + _token(glyph))
                coloured = True
            else:
                parts.append((_RESET if coloured else "") + _token(glyph))
                coloured = False
        lines.append("".join(parts) + (_RESET if coloured else "") + "\n")
    return "".join(lines)


@lru_cache(maxsize=4096)
def _xterm256_index(red: int, green: int, blue: int) -> int:
    """Return the nearest xterm-256 index among the 6x6x6 cube and the 24-step grey ramp."""
    best_index = 16
    best_dist = 1 << 60
    for cr, cg, cb, index in _XTERM256_TABLE:
        dist = (red - cr) ** 2 + (green - cg) ** 2 + (blue - cb) ** 2
        if dist < best_dist:
            best_dist = dist
            best_index = index
    return best_index


def _ansi16_index(red: int, green: int, blue: int) -> int:
    """Return the nearest of the 16 standard ANSI colours (0..15)."""
    best_index = 0
    best_dist = 1 << 60
    for index, (cr, cg, cb) in enumerate(_ANSI16_TABLE):
        dist = (red - cr) ** 2 + (green - cg) ** 2 + (blue - cb) ** 2
        if dist < best_dist:
            best_dist = dist
            best_index = index
    return best_index


def _ansi16_sgr(index: int, *, background: bool) -> int:
    """Return the SGR code of one 16-colour index, normal or bright."""
    base = (40 if background else 30) if index < 8 else (100 if background else 90)
    return base + (index if index < 8 else index - 8)


def _sgr(glyph: Glyph, color_mode: str = "truecolor") -> str:
    """Return the background then foreground SGR of a cell, empty if it paints nothing."""
    sequence = ""
    background = _rgb(glyph.paper)
    foreground = _rgb(glyph.fill)
    if color_mode == "256":
        if background is not None:
            index = _xterm256_index(*background)
            sequence += f"\x1b[48;5;{index}m"
        if foreground is not None:
            index = _xterm256_index(*foreground)
            sequence += f"\x1b[38;5;{index}m"
        return sequence
    if color_mode == "16":
        if background is not None:
            sequence += f"\x1b[{_ansi16_sgr(_ansi16_index(*background), background=True)}m"
        if foreground is not None:
            sequence += f"\x1b[{_ansi16_sgr(_ansi16_index(*foreground), background=False)}m"
        return sequence
    if background is not None:
        sequence += f"\x1b[48;2;{background[0]};{background[1]};{background[2]}m"
    if foreground is not None:
        sequence += f"\x1b[38;2;{foreground[0]};{foreground[1]};{foreground[2]}m"
    return sequence


def _html(cells: list[list[Glyph]], grid: CellGrid) -> str:
    """Return a standalone HTML page whose <pre> renders the same grid, text escaped."""
    body = "".join("".join(_span(glyph) for glyph in row) + "\n" for row in cells)
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        f"<title>Lattice export ({grid.cols}x{grid.rows})</title>\n"
        "<style>pre{font-family:monospace;line-height:1;margin:0;padding:0}</style>\n"
        "</head>\n<body>\n"
        f'<pre data-cols="{grid.cols}" data-rows="{grid.rows}">'
        + body
        + "</pre>\n</body>\n</html>\n"
    )


def _span(glyph: Glyph) -> str:
    """Return one escaped <span> carrying the cell's ink and paper colours."""
    styles: list[str] = []
    paper = _rgb(glyph.paper)
    if paper is not None:
        styles.append(f"background:#{paper[0]:02x}{paper[1]:02x}{paper[2]:02x}")
    ink = _rgb(glyph.fill)
    if ink is not None:
        styles.append(f"color:#{ink[0]:02x}{ink[1]:02x}{ink[2]:02x}")
    attributes = f' style="{";".join(styles)}"' if styles else ""
    return f"<span{attributes}>{html.escape(_token(glyph))}</span>"


__all__ = ["COLOR_MODES", "FORMATS", "render_text"]
