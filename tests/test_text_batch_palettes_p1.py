"""Lot P1.4: text-as-source, extended palette formats + Lospec, and batch --jobs.

Covers ``lattice/text_source.py`` (pure NumPy + Pillow rendering of a text source),
the ``.txt`` / ``.aco`` / ``.ase`` palette formats and the Lospec fetcher of
``lattice/palettes/io.py`` (network mocked, never touched), and the ``--jobs`` flag
of the ``batch`` verb in ``lattice/cli_shared.py`` (order and exit codes preserved).
"""

from __future__ import annotations

import io
import json
import struct
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple

import numpy as np
import pytest
from PIL import Image as PILImage

import lattice.cli_shared as cli_shared
import lattice.palettes.io as palette_io
from lattice.cli_shared import EXIT_OK, EXIT_RENDER, EXIT_USAGE, CliBackend
from lattice.palettes.io import (
    fetch_lospec_palette,
    hex_list,
    load_palette,
    parse_lospec_slug,
    save_palette,
)
from lattice.text_source import render_text_source

ROOT = Path(__file__).resolve().parents[1]
P1_MODULES = ("lattice/text_source.py", "lattice/palettes/io.py", "lattice/cli_shared.py")

_PAL = np.array(
    [[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]], dtype=np.float32
)


# ---------------------------------------------------------------------------
# lattice/text_source.py
# ---------------------------------------------------------------------------


def _ink(img: np.ndarray) -> np.ndarray:
    """Return the boolean mask of pixels clearly brighter than a black background."""
    return img[..., :3].max(axis=-1) > 0.5


def _row_bands(mask: np.ndarray) -> int:
    """Return how many separated horizontal bands of ink the mask holds."""
    rows = np.flatnonzero(mask.any(axis=1))
    if not len(rows):
        return 0
    return int(1 + np.count_nonzero(np.diff(rows) > 1))


def test_text_source_rgb_canvas_shape_dtype_and_background() -> None:
    """An opaque bg gives a float32 (H, W, 3) image filled with the bg colour."""
    img = render_text_source("I", width=64, height=48, font_size=24, padding=4,
                             bg="#102030", fg="#FFFFFF")
    assert img.shape == (48, 64, 3)
    assert img.dtype == np.float32
    assert float(img.min()) >= 0.0 and float(img.max()) <= 1.0
    assert np.allclose(img[0, 0], [0x10 / 255, 0x20 / 255, 0x30 / 255], atol=1 / 255)
    assert _ink(img).any()


def test_text_source_transparent_canvas_is_rgba() -> None:
    """bg=None gives a float32 (H, W, 4) image, transparent outside the ink."""
    img = render_text_source("I", width=64, height=48, font_size=24, padding=4, fg="#FFFFFF")
    assert img.shape == (48, 64, 4)
    assert img[0, 0].tolist() == [0.0, 0.0, 0.0, 0.0]
    assert _ink(img).any()
    assert float(img[..., 3].max()) > 0.9


def test_text_source_transparent_keyword_matches_none() -> None:
    """The literal bg "transparent" behaves exactly like bg=None."""
    img = render_text_source("I", width=64, height=48, font_size=24, padding=4,
                             bg="transparent")
    assert img.shape == (48, 64, 4)
    assert float(img[..., 3].min()) == 0.0


def test_text_source_fg_alpha_lands_in_the_rgba_canvas() -> None:
    """A #RRGGBBAA fg sets the alpha of the ink on a transparent canvas."""
    img = render_text_source("I", width=64, height=64, font_size=32, padding=4, fg="#FF000080")
    alpha = img[..., 3]
    assert float(alpha.min()) == 0.0
    assert abs(float(alpha.max()) - 128 / 255) < 0.02
    index = np.unravel_index(int(np.argmax(alpha)), alpha.shape)
    red, green, blue = img[index][:3]
    assert red > 0.95 and green < 0.05 and blue < 0.05


@pytest.mark.parametrize(
    "kwargs,match",
    [
        ({"width": 8}, r"width must be in \[16, 8000\]"),
        ({"width": 8001}, r"width must be in \[16, 8000\]"),
        ({"height": 15}, r"height must be in \[16, 8000\]"),
        ({"height": 9000}, r"height must be in \[16, 8000\]"),
        ({"font_size": 5}, "font_size must be >= 6"),
        ({"align": "justify"}, "align must be one of"),
        ({"fg": "#12345"}, "fg must be #RRGGBB"),
        ({"fg": "red"}, "fg must be #RRGGBB"),
        ({"fg": "#FF000"}, "fg must be #RRGGBB"),
        ({"bg": "#GGGGGG"}, "bg must be #RRGGBB"),
        ({"padding": -1}, "padding must be an integer >= 0"),
        ({"width": 64, "height": 64, "padding": 32}, "no room"),
        ({"line_spacing": 0.0}, "line_spacing must be > 0"),
        ({"line_spacing": float("inf")}, "line_spacing must be > 0"),
        ({"line_spacing": float("nan")}, "line_spacing must be > 0"),
        ({"line_spacing": -1.5}, "line_spacing must be > 0"),
    ],
)
def test_text_source_validates_its_arguments(kwargs: dict, match: str) -> None:
    """Every out-of-contract argument raises a ValueError naming the rule."""
    with pytest.raises(ValueError, match=match):
        render_text_source("x", **kwargs)


def test_text_source_rejects_empty_text() -> None:
    """An empty string is not a text source."""
    with pytest.raises(ValueError, match="non-empty"):
        render_text_source("")


def test_text_source_rejects_too_much_text() -> None:
    """More than 10000 characters or 500 lines raises ValueError."""
    with pytest.raises(ValueError, match="at most 10000 characters"):
        render_text_source("a" * 10001)
    with pytest.raises(ValueError, match="at most 500 lines"):
        render_text_source("\n".join(["x"] * 501))


@pytest.mark.parametrize("font_path", [b"/tmp/font.ttf", 123])
def test_text_source_rejects_invalid_font_path_types(font_path: object) -> None:
    """font_path must be str or os.PathLike, never bytes or another type."""
    with pytest.raises(ValueError, match="str or os.PathLike"):
        render_text_source("x", width=64, height=64, font_size=16, padding=4,
                           font_path=font_path)  # type: ignore[arg-type]


def test_text_source_rejects_directory_font_path(tmp_path: Path) -> None:
    """A font_path pointing to a directory is not a regular file."""
    with pytest.raises(ValueError, match="font file not found"):
        render_text_source("x", width=64, height=64, font_size=16, padding=4,
                           font_path=tmp_path)


def test_text_source_skips_lines_outside_the_canvas() -> None:
    """Lines completely above or below the canvas are not drawn."""
    img = render_text_source("\n".join(["X"] * 400), width=64, height=32,
                             font_size=24, padding=2, auto_fit=False, bg="#000000",
                             fg="#FFFFFF")
    assert img.shape == (32, 64, 3)
    assert _ink(img).any()


def test_text_source_missing_font_file_raises(tmp_path: Path) -> None:
    """A font_path that does not exist is a caller error."""
    with pytest.raises(ValueError, match="font file not found"):
        render_text_source("x", width=64, height=64, font_size=16, padding=4,
                           font_path=str(tmp_path / "nope.ttf"))


def test_text_source_unusable_font_file_raises(tmp_path: Path) -> None:
    """A font_path that is not a font is a caller error, not a crash."""
    fake = tmp_path / "fake.ttf"
    fake.write_bytes(b"this is not a font")
    with pytest.raises(ValueError, match="not a usable font"):
        render_text_source("x", width=64, height=64, font_size=16, padding=4,
                           font_path=str(fake))


def test_text_source_default_font_renders_ink() -> None:
    """With no font_path the default mono font (or Pillow's fallback) draws ink."""
    img = render_text_source("Hello", width=200, height=80, font_size=24, bg="#000000")
    assert _ink(img).any()


@pytest.mark.parametrize("align", ("left", "center", "right"))
def test_text_source_horizontal_alignment(align: str) -> None:
    """left/center/right place the ink at the matching edge of the content box."""
    width, padding = 200, 10
    img = render_text_source("AB", width=width, height=80, font_size=20, padding=padding,
                             bg="#000000", fg="#FFFFFF", align=align)
    cols = np.flatnonzero(_ink(img).any(axis=0))
    if align == "left":
        assert cols.min() >= padding - 2 and cols.min() <= padding + 8
    elif align == "right":
        assert cols.max() <= width - padding + 2 and cols.max() >= width - padding - 8
    else:
        middle = (cols.min() + cols.max()) / 2.0
        assert abs(middle - width / 2.0) <= 6


def test_text_source_multiline_block_is_vertically_centred() -> None:
    """Two lines form two ink bands, centred inside the padded content box."""
    width = height = 160
    padding = 10
    img = render_text_source("X\nY", width=width, height=height, font_size=24,
                             padding=padding, bg="#000000", fg="#FFFFFF")
    mask = _ink(img)
    assert _row_bands(mask) == 2
    rows = np.flatnonzero(mask.any(axis=1))
    top_gap = rows.min() - padding
    bottom_gap = (height - padding) - rows.max()
    assert abs(top_gap - bottom_gap) <= 6


def test_text_source_auto_fit_shrinks_into_the_content_box() -> None:
    """auto_fit reduces the font size until the text fits (width - 2p, height - 2p)."""
    kwargs = {"width": 120, "height": 48, "font_size": 96, "padding": 4,
              "bg": "#000000", "fg": "#FFFFFF"}
    fitted = render_text_source("MMMMMMMMMM", auto_fit=True, **kwargs)
    cols = np.flatnonzero(_ink(fitted).any(axis=0))
    rows = np.flatnonzero(_ink(fitted).any(axis=1))
    assert len(cols) and len(rows)
    assert cols.min() >= 4 - 1 and cols.max() <= 120 - 4 + 1
    assert rows.min() >= 4 - 1 and rows.max() <= 48 - 4 + 1
    plain = render_text_source("MMMMMMMMMM", auto_fit=False, **kwargs)
    cols2 = np.flatnonzero(_ink(plain).any(axis=0))
    rows2 = np.flatnonzero(_ink(plain).any(axis=1))
    overflows = (cols2.min() < 4 or cols2.max() > 120 - 4 - 1
                 or rows2.min() < 4 or rows2.max() > 48 - 4 - 1)
    assert overflows


def test_text_source_auto_fit_has_an_eight_pixel_floor() -> None:
    """Even a 16x16 canvas renders: the font size stops at the 8 px floor."""
    img = render_text_source("MM", width=16, height=16, font_size=96, padding=0,
                             bg="#000000", auto_fit=True)
    assert img.shape == (16, 16, 3)


# ---------------------------------------------------------------------------
# lattice/palettes/io.py: .txt, .aco, .ase
# ---------------------------------------------------------------------------


def test_txt_round_trip_is_paintnet_format(tmp_path: Path) -> None:
    """save_palette writes the Paint.NET header and FFRRGGBB lines; load reads them back."""
    path = tmp_path / "pal.txt"
    save_palette(path, _PAL, name="Test")
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "; Paint.NET Palette File"
    assert lines[1:] == ["FF" + value[1:] for value in hex_list(_PAL)]
    assert np.array_equal(load_palette(path), _PAL)


def test_txt_loads_paintnet_and_lospec_lines(tmp_path: Path) -> None:
    """8-digit AARRGGBB (alpha dropped), 6-digit RRGGBB, "#" prefix, ";" comments, CRLF."""
    path = tmp_path / "mix.txt"
    path.write_text(
        "; Paint.NET Palette File\r\n; a comment\r\n\r\n80FF0000\r\n00FF00\r\n#0000FF\r\n",
        encoding="utf-8",
    )
    expected = np.array([[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]], dtype=np.float32)
    assert np.array_equal(load_palette(path), expected)


def test_txt_parser_tolerates_utf8_bom(tmp_path: Path) -> None:
    """A UTF-8 BOM before the first line is stripped."""
    path = tmp_path / "bom.txt"
    path.write_bytes(b"\xef\xbb\xbf; Paint.NET Palette File\nFF0000\n00FF00\n")
    expected = np.array([[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]], dtype=np.float32)
    assert np.array_equal(load_palette(path), expected)


@pytest.mark.parametrize("suffix", (".txt", ".aco", ".ase"))
def test_palette_files_over_the_size_cap_are_rejected(tmp_path: Path, suffix: str) -> None:
    """A palette file larger than 16 MiB is refused before it is read."""
    path = tmp_path / f"big{suffix}"
    with open(path, "wb") as handle:
        handle.truncate(palette_io.MAX_PALETTE_FILE_BYTES + 1)
    with pytest.raises(ValueError, match="exceeds"):
        load_palette(path)


def test_txt_rejects_bad_line_and_short_palette(tmp_path: Path) -> None:
    """A malformed line names its line number; a single colour is not a palette."""
    bad = tmp_path / "bad.txt"
    bad.write_text("FF0000\nZZZZZZ\n", encoding="utf-8")
    with pytest.raises(ValueError, match="line 2"):
        load_palette(bad)
    one = tmp_path / "one.txt"
    one.write_text("FF0000\n", encoding="utf-8")
    with pytest.raises(ValueError, match="2 to 256"):
        load_palette(one)


def test_uppercase_txt_extension_is_accepted(tmp_path: Path) -> None:
    """The extension match is case-insensitive."""
    path = tmp_path / "pal.TXT"
    save_palette(path, _PAL)
    assert np.array_equal(load_palette(path), _PAL)


def test_hex_and_gpl_still_round_trip(tmp_path: Path) -> None:
    """The historical formats keep working unchanged."""
    for suffix in (".hex", ".gpl"):
        path = tmp_path / f"pal{suffix}"
        save_palette(path, _PAL, name="T")
        assert np.array_equal(load_palette(path), _PAL)


def _aco(version: int, entries: list[tuple[int, tuple[int, ...], str]]) -> bytes:
    """Build a binary .aco swatch: version, count, then space + 4 x uint16 (+ v2 name)."""
    out = struct.pack(">HH", version, len(entries))
    for space, components, name in entries:
        out += struct.pack(">H4H", space, *components)
        if version == 2:
            encoded = name.encode("utf-16-be")
            out += struct.pack(">H", len(encoded) // 2) + encoded
    return out


def test_aco_version_1_rgb(tmp_path: Path) -> None:
    """Version 1 entries are space + four 16-bit components, big-endian."""
    path = tmp_path / "sw.aco"
    path.write_bytes(_aco(1, [(0, (0xFFFF, 0, 0, 0), ""), (0, (0, 0x8000, 0xFFFF, 0), "")]))
    palette = load_palette(path)
    assert np.allclose(palette, [[1.0, 0.0, 0.0], [0.0, 0x8000 / 65535, 1.0]], atol=1e-6)


def test_aco_version_2_reads_past_the_names(tmp_path: Path) -> None:
    """Version 2 appends a UTF-16BE name per entry; the colours still parse."""
    path = tmp_path / "sw.aco"
    path.write_bytes(_aco(2, [(0, (0xFFFF, 0, 0, 0), "Red"), (0, (0, 0xFFFF, 0, 0), "Green")]))
    expected = np.array([[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]], dtype=np.float32)
    assert np.array_equal(load_palette(path), expected)


@pytest.mark.parametrize(
    "space,components,expected",
    [
        (1, (0x8000, 0xFFFF, 0xFFFF, 0), [0.0, 1.0, 1.0]),  # HSB ~180 deg, full sat/val
        (8, (10000, 0, 0, 0), [1.0, 1.0, 1.0]),  # grayscale white at 10000
        (2, (0, 0xFFFF, 0xFFFF, 0xFFFF), [0.0, 1.0, 1.0]),  # CMYK pure cyan
    ],
)
def test_aco_color_spaces(tmp_path: Path, space: int, components: tuple[int, ...],
                          expected: list[float]) -> None:
    """HSB, grayscale and CMYK swatches convert to RGB."""
    path = tmp_path / "sw.aco"
    path.write_bytes(_aco(1, [(space, components, ""), (0, (0xFFFF, 0xFFFF, 0xFFFF, 0), "")]))
    palette = load_palette(path)
    assert np.allclose(palette[0], expected, atol=1e-3)
    assert np.allclose(palette[1], [1.0, 1.0, 1.0], atol=1e-6)


def test_aco_grayscale_uses_adobe_0_to_10000_scale(tmp_path: Path) -> None:
    """Grayscale is 0..10000 (0 black, 10000 white), clamped above 10000."""
    path = tmp_path / "gray.aco"
    path.write_bytes(_aco(1, [
        (8, (5000, 0, 0, 0), ""),
        (8, (0, 0, 0, 0), ""),
        (8, (0xFFFF, 0, 0, 0), ""),
    ]))
    palette = load_palette(path)
    assert np.allclose(palette, [[0.5, 0.5, 0.5], [0.0, 0.0, 0.0], [1.0, 1.0, 1.0]],
                       atol=1e-6)


def test_aco_unsupported_spaces_are_skipped(tmp_path: Path) -> None:
    """Lab and other spaces are consumed and ignored, not fatal."""
    path = tmp_path / "sw.aco"
    path.write_bytes(_aco(1, [
        (7, (0x8000, 0x8000, 0x8000, 0), ""),
        (0, (0xFFFF, 0, 0, 0), ""),
        (9, (0, 0, 0, 0), ""),
        (0, (0, 0xFFFF, 0, 0), ""),
    ]))
    expected = np.array([[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]], dtype=np.float32)
    assert np.array_equal(load_palette(path), expected)


def test_aco_with_too_few_valid_colors_raises(tmp_path: Path) -> None:
    """Fewer than two usable swatches cannot be a palette."""
    path = tmp_path / "sw.aco"
    path.write_bytes(_aco(1, [(7, (0, 0, 0, 0), ""), (7, (1, 1, 1, 0), "")]))
    with pytest.raises(ValueError, match="2 to 256"):
        load_palette(path)


def test_aco_rejects_bad_version_and_truncation(tmp_path: Path) -> None:
    """An unknown version or a truncated entry is a ValueError."""
    bad = tmp_path / "v3.aco"
    bad.write_bytes(struct.pack(">HH", 3, 0))
    with pytest.raises(ValueError, match="version 3"):
        load_palette(bad)
    short = tmp_path / "short.aco"
    short.write_bytes(struct.pack(">HH", 1, 4))
    with pytest.raises(ValueError, match="truncated"):
        load_palette(short)


def _ase_block(block_type: int, body: bytes) -> bytes:
    """Build one length-prefixed .ase block."""
    return struct.pack(">HI", block_type, len(body)) + body


def _ase_color_entry(name: str, model: bytes, values: tuple[float, ...]) -> bytes:
    """Build one 0x0001 .ase colour entry: UTF-16BE name, model, float32 components."""
    encoded = name.encode("utf-16-be")
    body = struct.pack(">H", len(encoded) // 2) + encoded + model
    body += struct.pack(f">{len(values)}f", *values)
    return _ase_block(0x0001, body)


def _ase_file(*blocks: bytes) -> bytes:
    """Build a whole .ase file: ASEF magic, version 1.0, block count, blocks."""
    return b"ASEF" + struct.pack(">HHI", 1, 0, len(blocks)) + b"".join(blocks)


def test_ase_reads_rgb_gray_and_cmyk_entries(tmp_path: Path) -> None:
    """RGB, Gray and CMYK colour entries parse; group blocks are skipped by length."""
    path = tmp_path / "sw.ase"
    path.write_bytes(_ase_file(
        _ase_color_entry("red", b"RGB ", (1.0, 0.0, 0.0)),
        _ase_color_entry("half", b"Gray", (0.5,)),
        _ase_color_entry("cyan", b"CMYK", (1.0, 0.0, 0.0, 0.0)),
        _ase_block(0xC001, b"\x00\x00"),
    ))
    palette = load_palette(path)
    assert np.allclose(palette, [[1.0, 0.0, 0.0], [0.5, 0.5, 0.5], [0.0, 1.0, 1.0]], atol=1e-6)


def test_ase_lab_entries_are_skipped(tmp_path: Path) -> None:
    """LAB entries are ignored; the two RGB ones still make the palette."""
    path = tmp_path / "sw.ase"
    path.write_bytes(_ase_file(
        _ase_color_entry("lab", b"LAB ", (50.0, 0.0, 0.0)),
        _ase_color_entry("a", b"RGB ", (1.0, 1.0, 0.0)),
        _ase_color_entry("b", b"RGB ", (0.0, 0.0, 1.0)),
    ))
    expected = np.array([[1.0, 1.0, 0.0], [0.0, 0.0, 1.0]], dtype=np.float32)
    assert np.array_equal(load_palette(path), expected)


def test_ase_with_too_few_valid_colors_raises(tmp_path: Path) -> None:
    """Only LAB entries means no usable colour at all."""
    path = tmp_path / "sw.ase"
    path.write_bytes(_ase_file(
        _ase_color_entry("l1", b"LAB ", (0.0, 0.0, 0.0)),
        _ase_color_entry("l2", b"LAB ", (1.0, 1.0, 1.0)),
    ))
    with pytest.raises(ValueError, match="2 to 256"):
        load_palette(path)


@pytest.mark.parametrize(
    "model,values",
    [
        (b"RGB ", (float("nan"), 0.0, 0.0)),
        (b"Gray", (float("inf"),)),
        (b"CMYK", (0.0, float("-inf"), 0.0, 0.0)),
    ],
)
def test_ase_rejects_non_finite_components(
    tmp_path: Path, model: bytes, values: tuple[float, ...]
) -> None:
    """NaN or Inf in an .ase colour entry is a ValueError, not a silent colour."""
    path = tmp_path / "nan.ase"
    path.write_bytes(_ase_file(
        _ase_color_entry("bad", model, values),
        _ase_color_entry("ok", b"RGB ", (0.0, 0.0, 1.0)),
        _ase_color_entry("ok2", b"RGB ", (0.0, 1.0, 0.0)),
    ))
    with pytest.raises(ValueError, match="non-finite"):
        load_palette(path)


def test_ase_rejects_bad_magic_and_truncation(tmp_path: Path) -> None:
    """A file without the ASEF magic, or with a truncated block, is a ValueError."""
    bad = tmp_path / "bad.ase"
    bad.write_bytes(b"NOPE" + struct.pack(">HHI", 1, 0, 1))
    with pytest.raises(ValueError, match="ASEF"):
        load_palette(bad)
    short = tmp_path / "short.ase"
    short.write_bytes(b"ASEF" + struct.pack(">HHI", 1, 0, 2) + b"\x00\x01\x00")
    with pytest.raises(ValueError, match="truncated"):
        load_palette(short)


# ---------------------------------------------------------------------------
# lattice/palettes/io.py: Lospec
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "given,expected",
    [
        ("endesga-32", "endesga-32"),
        ("https://lospec.com/palette-list/endesga-32", "endesga-32"),
        ("https://lospec.com/palette-list/endesga-32/", "endesga-32"),
        ("http://lospec.com/palette-list/pico-8", "pico-8"),
        ("lospec.com/palette-list/gameboy", "gameboy"),
        ("www.lospec.com/palette-list/bw", "bw"),
    ],
)
def test_parse_lospec_slug_accepts_slugs_and_lospec_urls(given: str, expected: str) -> None:
    """Bare slugs and lospec.com palette-list URLs both yield the strict slug."""
    assert parse_lospec_slug(given) == expected


@pytest.mark.parametrize(
    "given",
    [
        "",
        "Endesga-32",
        "endesga_32",
        "endesga 32",
        "https://example.com/palette-list/endesga-32",
        "https://lospec.com.evil.example/endesga-32",
        "ftp://lospec.com/palette-list/endesga-32",
        "https://lospec.com/other/endesga-32",
        "https://lospec.com/palette-list/endesga-32.json",
        "some/random/path",
    ],
)
def test_parse_lospec_slug_rejects_everything_else(given: str) -> None:
    """Uppercase, foreign domains, wrong schemes/paths and non-slugs are rejected."""
    with pytest.raises(ValueError):
        parse_lospec_slug(given)


class _FakeResponse:
    """A context-manager response holding a fixed payload, like urlopen returns."""

    def __init__(self, payload: bytes) -> None:
        self._buffer = io.BytesIO(payload)

    def read(self, size: int = -1) -> bytes:
        return self._buffer.read(size)

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


class _FakeOpener:
    """A stand-in for the urllib opener recording the request and timeout."""

    def __init__(self, payload: bytes, captured: dict) -> None:
        self._payload = payload
        self._captured = captured

    def open(
        self, request: urllib.request.Request, timeout: float | None = None
    ) -> _FakeResponse:
        self._captured["url"] = request.full_url
        self._captured["timeout"] = timeout
        self._captured["agent"] = request.get_header("User-agent")
        return _FakeResponse(self._payload)


def _patch_urlopen(monkeypatch: pytest.MonkeyPatch, payload: bytes, captured: dict) -> None:
    """Replace build_opener with a fake recording the request and returning payload."""

    def fake_build_opener(*handlers: object) -> _FakeOpener:
        captured["handlers"] = handlers
        return _FakeOpener(payload, captured)

    monkeypatch.setattr(urllib.request, "build_opener", fake_build_opener)


_LOSPEC_JSON = json.dumps({
    "name": "Endesga 32",
    "colors": ["0F380F", "306230", "8BAC0F", "9BBC0F"],
}).encode("utf-8")


def test_fetch_lospec_palette_reads_name_and_colors(monkeypatch: pytest.MonkeyPatch) -> None:
    """The slug JSON yields (name, float32 palette) and hits the right URL with a UA."""
    captured: dict = {}
    _patch_urlopen(monkeypatch, _LOSPEC_JSON, captured)
    name, palette = fetch_lospec_palette("endesga-32", timeout=3.0)
    assert name == "Endesga 32"
    assert palette.dtype == np.float32 and palette.shape == (4, 3)
    assert np.allclose(palette[0], [0x0F / 255, 0x38 / 255, 0x0F / 255], atol=1e-6)
    assert captured["url"] == "https://lospec.com/palette-list/endesga-32.json"
    assert captured["timeout"] == 3.0
    assert "Lattice" in captured["agent"]
    assert any(
        isinstance(handler, palette_io._LospecRedirectHandler)
        for handler in captured["handlers"]
    )


def test_fetch_lospec_palette_accepts_a_full_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """A palette-list URL is normalised to the same .json endpoint."""
    captured: dict = {}
    _patch_urlopen(monkeypatch, _LOSPEC_JSON, captured)
    name, _ = fetch_lospec_palette("https://lospec.com/palette-list/endesga-32/")
    assert name == "Endesga 32"
    assert captured["url"].endswith("/endesga-32.json")


def test_fetch_lospec_palette_caps_the_download(monkeypatch: pytest.MonkeyPatch) -> None:
    """A payload larger than 512 Kio is refused before parsing."""
    _patch_urlopen(monkeypatch, b"x" * (512 * 1024 + 1), {})
    with pytest.raises(ValueError, match="exceeds"):
        fetch_lospec_palette("endesga-32")


@pytest.mark.parametrize(
    "payload,match",
    [
        (b"{not json", "invalid JSON"),
        (json.dumps({"colors": ["FF0000", "00FF00"]}).encode(), "name"),
        (json.dumps({"name": "x"}).encode(), "colors"),
        (json.dumps({"name": "x", "colors": ["FF0000"]}).encode(), "2 to 256"),
        (json.dumps({"name": "x", "colors": ["GGGGGG", "00FF00"]}).encode(), "invalid hex"),
        (json.dumps({"name": "x", "colors": [1, 2]}).encode(), "hex strings"),
        (json.dumps(["not", "an", "object"]).encode(), "JSON object"),
        (b"[" * 10000, "invalid JSON"),
    ],
)
def test_fetch_lospec_palette_rejects_bad_payloads(
    monkeypatch: pytest.MonkeyPatch, payload: bytes, match: str
) -> None:
    """Malformed JSON documents raise ValueError naming the problem."""
    _patch_urlopen(monkeypatch, payload, {})
    with pytest.raises(ValueError, match=match):
        fetch_lospec_palette("endesga-32")


def test_fetch_lospec_palette_never_calls_urlopen_for_foreign_domains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-lospec.com URL is rejected before any network call."""

    def fail(*args: object, **kwargs: object) -> None:
        raise AssertionError("build_opener must not be called")

    monkeypatch.setattr(urllib.request, "build_opener", fail)
    with pytest.raises(ValueError, match="lospec.com"):
        fetch_lospec_palette("https://example.com/palette-list/endesga-32")


@pytest.mark.parametrize(
    "newurl",
    [
        "http://evil.com/palette-list/endesga-32.json",
        "https://evil.com/palette-list/endesga-32.json",
        "http://lospec.com/palette-list/endesga-32.json",
        "file:///etc/passwd",
    ],
)
def test_lospec_redirect_handler_rejects_external_or_unsafe_targets(newurl: str) -> None:
    """Redirects off https://lospec.com (including file://) raise ValueError."""
    handler = palette_io._LospecRedirectHandler()
    request = urllib.request.Request("https://lospec.com/palette-list/endesga-32.json")
    with pytest.raises(ValueError, match="redirect"):
        handler.redirect_request(request, None, 302, "Found", {}, newurl)


def test_lospec_redirect_handler_allows_https_lospec() -> None:
    """An https redirect kept on lospec.com is still followed."""
    handler = palette_io._LospecRedirectHandler()
    request = urllib.request.Request("https://lospec.com/palette-list/endesga-32.json")
    redirected = handler.redirect_request(
        request, None, 302, "Found", {}, "https://lospec.com/palette-list/other.json"
    )
    assert isinstance(redirected, urllib.request.Request)
    assert redirected.full_url.endswith("/other.json")


# ---------------------------------------------------------------------------
# lattice/cli_shared.py: batch --jobs
# ---------------------------------------------------------------------------


class _Export(NamedTuple):
    """The minimal export record the shared batch verb reads."""

    path: Path
    fmt: str
    size: int
    warnings: list[str]


class _DocumentError(Exception):
    """The fake backend's per-file failure."""


def _load_image(path: Path) -> np.ndarray:
    if Path(path).name.startswith("bad"):
        raise _DocumentError("cannot decode")
    with PILImage.open(path) as handle:
        return np.asarray(handle.convert("RGB"), dtype=np.float32) / 255.0


def _write_render(image: np.ndarray, preset: object, path: Path, fmt: str) -> _Export:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    PILImage.fromarray(np.asarray(image * 255.0, dtype=np.uint8)).save(path, format="PNG")
    return _Export(path, fmt, path.stat().st_size, [])


def _test_backend() -> CliBackend:
    """A backend whose renders are deterministic, so parallel bytes can be compared."""
    return CliBackend(
        prog="lattice-test",
        version="0.0",
        read_preset=lambda path: json.loads(Path(path).read_text(encoding="utf-8")),
        render_preset=lambda image, preset: np.asarray(image * 255.0, dtype=np.uint8),
        write_render=_write_render,
        load_image=_load_image,
        format_of=lambda name: Path(name).suffix.lstrip(".").lower() or "png",
        target_path=lambda name, fmt: Path(name).with_suffix(f".{fmt}"),
        document_error=_DocumentError,
        preset_tools=None,
        formats=("png",),
        extra_verbs=(),
    )


@pytest.fixture
def backend() -> object:
    """Install the fake backend for the duration of one test, then restore the old one."""
    previous = cli_shared._BACKEND
    cli_shared.install(_test_backend())
    yield
    cli_shared._BACKEND = previous


def _batch_sources(tmp_path: Path, images: dict[str, tuple[int, int, int]]) -> Path:
    """Write one solid PNG per entry into tmp_path/src plus a preset file; return src."""
    src = tmp_path / "src"
    src.mkdir(exist_ok=True)
    for name, color in images.items():
        PILImage.new("RGB", (24, 18), color).save(src / name)
    (tmp_path / "preset.json").write_text('{"version": 1}', encoding="utf-8")
    return src


def _run_batch(tmp_path: Path, src: Path, out: str, *extra: str) -> int:
    """Run the shared batch verb with --json and return its exit code."""
    return cli_shared.main([
        "batch", "--preset", str(tmp_path / "preset.json"), "--in", str(src),
        "--out", str(tmp_path / out), "--json", *extra,
    ])


def test_batch_jobs_flag_is_registered_with_default_one(backend: object) -> None:
    """The batch verb exposes --jobs/-j, int, default 1."""
    parser = cli_shared._build_parser()
    batch = parser._subparsers._group_actions[0].choices["batch"]
    action = next(a for a in batch._actions if a.dest == "jobs")
    assert action.default == 1
    assert "--jobs" in action.option_strings and "-j" in action.option_strings


def test_batch_without_jobs_stays_sequential_and_ordered(
    backend: object, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """No --jobs means jobs=1: every file is written, in sorted order, exit 0."""
    src = _batch_sources(tmp_path, {"a.png": (255, 0, 0), "b.png": (0, 255, 0)})
    code = _run_batch(tmp_path, src, "out")
    payload = json.loads(capsys.readouterr().out)
    assert code == EXIT_OK
    assert payload["ok"] is True and payload["errors"] == []
    assert [Path(f).name for f in payload["files"]] == ["a.png", "b.png"]


def test_batch_parallel_matches_serial_byte_for_byte(
    backend: object, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--jobs 4 and -j 3 write the same files, in the same order, with the same bytes."""
    images = {f"i{index}.png": (index * 40 % 256, 90, 200 - index * 30) for index in range(5)}
    src = _batch_sources(tmp_path, images)
    codes, payloads = [], []
    for name, extra in (("serial", ()), ("parallel", ("--jobs", "4")), ("alias", ("-j", "3"))):
        codes.append(_run_batch(tmp_path, src, name, *extra))
        payloads.append(json.loads(capsys.readouterr().out))
    assert codes == [EXIT_OK, EXIT_OK, EXIT_OK]
    ordered = [str(tmp_path / "serial" / name) for name in sorted(images)]
    assert payloads[0]["files"] == ordered
    assert [Path(f).name for f in payloads[1]["files"]] == sorted(images)
    assert [Path(f).name for f in payloads[2]["files"]] == sorted(images)
    for name in sorted(images):
        serial = (tmp_path / "serial" / name).read_bytes()
        assert (tmp_path / "parallel" / name).read_bytes() == serial
        assert (tmp_path / "alias" / name).read_bytes() == serial


def test_batch_jobs_zero_is_a_usage_error(
    backend: object, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--jobs 0 exits 1 with a usage message, on stderr and in the JSON report."""
    src = _batch_sources(tmp_path, {"a.png": (1, 2, 3)})
    code = _run_batch(tmp_path, src, "out", "--jobs", "0")
    captured = capsys.readouterr()
    assert code == EXIT_USAGE
    assert "--jobs must be >= 1" in captured.err
    payload = json.loads(captured.out)
    assert payload["ok"] is False and "--jobs" in payload["errors"][0]


def test_batch_parallel_keeps_report_order_and_exit_code_with_errors(
    backend: object, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """With --jobs 4, files and errors stay in input order and the exit code is 2."""
    src = _batch_sources(tmp_path, {
        "a.png": (255, 0, 0),
        "b.png": (0, 255, 0),
        "bad1.png": (9, 9, 9),
        "bad2.png": (8, 8, 8),
        "c.png": (0, 0, 255),
    })
    code = _run_batch(tmp_path, src, "out", "--jobs", "4")
    payload = json.loads(capsys.readouterr().out)
    assert code == EXIT_RENDER
    assert payload["ok"] is False
    assert [Path(f).name for f in payload["files"]] == ["a.png", "b.png", "c.png"]
    assert payload["errors"] == [
        f"{src / 'bad1.png'}: cannot decode",
        f"{src / 'bad2.png'}: cannot decode",
    ]
    code1 = _run_batch(tmp_path, src, "out1")
    payload1 = json.loads(capsys.readouterr().out)
    assert code1 == EXIT_RENDER
    assert [Path(f).name for f in payload1["files"]] == ["a.png", "b.png", "c.png"]
    assert [
        f"{Path(error.split(': ', 1)[0]).name}: {error.split(': ', 1)[1]}"
        for error in payload1["errors"]
    ] == [
        "bad1.png: cannot decode", "bad2.png: cannot decode",
    ]


def test_batch_jobs_may_exceed_the_file_count(
    backend: object, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """max_workers is clamped to the number of files, so -j 16 on 2 files works."""
    src = _batch_sources(tmp_path, {"a.png": (1, 1, 1), "b.png": (2, 2, 2)})
    code = _run_batch(tmp_path, src, "out", "-j", "16")
    payload = json.loads(capsys.readouterr().out)
    assert code == EXIT_OK
    assert len(payload["files"]) == 2


def test_batch_jobs_clamps_workers_to_the_maximum(
    backend: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str]
) -> None:
    """--jobs 100000 spawns at most MAX_BATCH_WORKERS threads, never one per file."""
    count = cli_shared.MAX_BATCH_WORKERS + 2
    images = {f"i{index:03d}.png": (index % 256, 10, 20) for index in range(count)}
    src = _batch_sources(tmp_path, images)
    seen: list[int | None] = []

    class _Pool(ThreadPoolExecutor):
        def __init__(self, max_workers: int | None = None, *args: object,
                     **kwargs: object) -> None:
            seen.append(max_workers)
            super().__init__(max_workers, *args, **kwargs)

    monkeypatch.setattr(cli_shared, "ThreadPoolExecutor", _Pool)
    code = _run_batch(tmp_path, src, "out", "--jobs", "100000")
    capsys.readouterr()
    assert code == EXIT_OK
    assert seen == [min(100000, count, cli_shared.MAX_BATCH_WORKERS)]
    assert seen[0] <= cli_shared.MAX_BATCH_WORKERS


def test_batch_unexpected_error_cancels_queued_futures(
    backend: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str]
) -> None:
    """An unexpected exception shuts the pool down cancelling queued futures."""
    src = _batch_sources(tmp_path, {
        "a.png": (1, 1, 1), "boom.png": (2, 2, 2),
        "c.png": (3, 3, 3), "d.png": (4, 4, 4),
    })
    current = cli_shared._backend()
    original_load = current.load_image

    def exploding_load(path: Path) -> np.ndarray:
        if Path(path).name == "boom.png":
            raise RuntimeError("unexpected boom")
        return original_load(path)

    cli_shared.install(current._replace(load_image=exploding_load))
    pools: list = []

    class _Pool(ThreadPoolExecutor):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            self.shutdown_calls: list[tuple[bool, bool]] = []
            pools.append(self)

        def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
            self.shutdown_calls.append((wait, cancel_futures))
            super().shutdown(wait=wait, cancel_futures=cancel_futures)

    monkeypatch.setattr(cli_shared, "ThreadPoolExecutor", _Pool)
    code = _run_batch(tmp_path, src, "out", "--jobs", "4")
    payload = json.loads(capsys.readouterr().out)
    assert code == EXIT_RENDER
    assert payload["errors"] == ["batch failed: unexpected boom"]
    assert len(pools) == 1
    assert pools[0].shutdown_calls == [(False, True)]


# ---------------------------------------------------------------------------
# Hygiene: no Qt, no typographic dashes in the P1.4 files
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rel", P1_MODULES)
def test_p1_modules_never_mention_pyside6(rel: str) -> None:
    """The P1.4 engine modules stay importable without the GUI extra."""
    assert "PySide6" not in (ROOT / rel).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "rel", ["lattice/text_source.py", "lattice/palettes/io.py",
            "tests/test_text_batch_palettes_p1.py"]
)
def test_p1_files_contain_no_cadratin_or_demi_cadratin(rel: str) -> None:
    """No em dash or en dash anywhere in the files this lot creates or rewrites.

    cli_shared.py is not listed because its pre-existing docstrings already carry
    typographic dashes; the lines this lot adds to it are dash-free (checked by the
    git-diff assertion below).
    """
    text = (ROOT / rel).read_text(encoding="utf-8")
    assert "\u2014" not in text
    assert "\u2013" not in text


def test_cli_shared_batch_hunks_contain_no_cadratin_or_demi_cadratin() -> None:
    """The code this lot adds to cli_shared.py (batch helper, verb, --jobs flag) uses
    plain ASCII hyphens only; pre-existing docstrings elsewhere in the file are not
    this lot's and are left alone."""
    source = (ROOT / "lattice/cli_shared.py").read_text(encoding="utf-8")
    start = source.index("def _batch_render_one")
    end = source.index("def _cmd_presets_list")
    hunk = source[start:end]
    assert "\u2014" not in hunk and "\u2013" not in hunk
    jobs_line = next(line for line in source.splitlines() if '"--jobs"' in line)
    assert "\u2014" not in jobs_line and "\u2013" not in jobs_line
