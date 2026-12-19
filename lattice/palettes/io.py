"""Palette import and export (T05), extended with Paint.NET .txt, .aco, .ase and Lospec.

Beyond the historical ``.hex`` and ``.gpl`` formats, ``load_palette`` reads the plain
``.txt`` palettes of Paint.NET and Lospec (one AARRGGBB or RRGGBB colour per line,
``;`` comments), the binary Adobe ``.aco`` swatches (versions 1 and 2, RGB/HSB/CMYK/
Grayscale colour spaces) and the Adobe ``.ase`` exchange files (``ASEF`` blocks).
``save_palette`` writes ``.txt`` back in the Paint.NET layout. ``fetch_lospec_palette``
pulls a palette straight from lospec.com by slug, through ``urllib`` only, so the module
stays importable and testable without a network. No GUI toolkit is imported here.
"""

from __future__ import annotations

import colorsys
import json
import math
import re
import string
import struct
import urllib.parse
import urllib.request
from pathlib import Path

import numpy as np

import lattice
from lattice.types import Palette

_HEX_DIGITS = frozenset(string.hexdigits)
MIN_COLORS = 2
MAX_COLORS = 256
_GPL_HEADER = "GIMP Palette"
_GPL_KEYS = ("Name:", "Columns:")
_HEADER = re.compile(r"^[A-Za-z][A-Za-z ]*:")
_HASHED = re.compile(r"#([0-9A-Fa-f]{6})(?![0-9A-Fa-f])")
_BARE = re.compile(r"(?<![0-9A-Za-z])([0-9A-Fa-f]{6})(?![0-9A-Za-z])")
_TXT_LINE = re.compile(r"^#?([0-9A-Fa-f]{8}|[0-9A-Fa-f]{6})$")
_PAINTNET_HEADER = "; Paint.NET Palette File"
# Adobe colour space ids of the .aco swatch format.
_ACO_RGB, _ACO_HSB, _ACO_CMYK, _ACO_GRAY = 0, 1, 2, 8
# Defensive cap on palette files read into memory (16 MiB).
MAX_PALETTE_FILE_BYTES = 16 * 1024 * 1024
# Adobe Swatch Exchange: block types and colour models we read.
_ASE_MAGIC = b"ASEF"
_ASE_COLOR_ENTRY = 0x0001
_ASE_COMPONENTS = {"RGB": 3, "Gray": 1, "CMYK": 4}
# Lospec palette-list endpoint, slug grammar and download cap (512 Kio).
LOSPEC_BASE = "https://lospec.com/palette-list"
LOSPEC_MAX_BYTES = 512 * 1024
_LOSPEC_SLUG = re.compile(r"^[a-z0-9-]+$")
_LOSPEC_PATH = re.compile(r"^/palette-list/([a-z0-9-]+)/?$")
_LOSPEC_HOSTS = ("lospec.com", "www.lospec.com")
_LOSPEC_USER_AGENT = f"{lattice.APP_NAME}/{lattice.__version__} (lospec palette fetch)"


def _to_rgb8(p: Palette) -> np.ndarray:
    """Return the palette as uint8 RGB, rounding half up and clipping."""
    return np.floor(np.clip(p, 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8)


def _parse_hex(text: str, where: str) -> list[float]:
    """Parse one RRGGBB token into a float colour, raising ValueError on bad input."""
    if len(text) != 6 or not set(text) <= _HEX_DIGITS:
        raise ValueError(f"{where}: invalid hex colour {text!r}")
    return [int(text[i : i + 2], 16) / 255.0 for i in (0, 2, 4)]


def hex_list(p: Palette) -> list[str]:
    """Return the palette as uppercase "#RRGGBB" strings."""
    return [f"#{r:02X}{g:02X}{b:02X}" for r, g, b in _to_rgb8(p)]


def from_hex_list(values: list[str]) -> Palette:
    """Parse "#RRGGBB" strings into a palette, raising ValueError on a bad entry."""
    colors = []
    for position, value in enumerate(values, start=1):
        text = value.strip()
        if text.startswith("#"):
            text = text[1:]
        colors.append(_parse_hex(text, f"line {position}"))
    return np.array(colors, dtype=np.float32).reshape(-1, 3)


def from_hex_text(text: str) -> Palette:
    """Parse a pasted list of hex colours, ignoring any surrounding prose.

    Hashed codes ("#RRGGBB") win when the text contains any, so a sentence that
    happens to hold a six-letter word is not read as a colour. Otherwise bare
    "RRGGBB" tokens delimited by non-alphanumerics are used.
    """
    hashed = _HASHED.findall(text)
    tokens = hashed if hashed else _BARE.findall(text)
    if not MIN_COLORS <= len(tokens) <= MAX_COLORS:
        raise ValueError(
            f"a palette needs {MIN_COLORS} to {MAX_COLORS} colours, got {len(tokens)}"
        )
    return np.array([_parse_hex(token, "pasted text") for token in tokens], dtype=np.float32)


def _read_hex(path: Path) -> list[list[float]]:
    """Parse a .hex file, tolerating headers, blank lines, "; " comments and CRLF.

    A line is a colour when it starts with a hex triplet, optionally followed by a
    tab-separated name. A "#" line whose body starts with a "key:" header is a
    comment, which is how the library files carry their source and licence.
    """
    colors: list[list[float]] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        text = line.strip()
        if not text or text.startswith(";"):
            continue
        if text.startswith("#"):
            text = text[1:].strip()
            if not text or _HEADER.match(text):
                continue
        colors.append(_parse_color_line(text, f"{path}: line {number}"))
    return colors


def _parse_color_line(text: str, where: str) -> list[float]:
    """Parse "RRGGBB" or "R G B" followed by an optional name into a float colour."""
    parts = text.split()
    if len(parts) >= 3 and all(part.isdigit() for part in parts[:3]):
        channels = [int(part) for part in parts[:3]]
        if any(channel > 255 for channel in channels):
            raise ValueError(f"{where}: channel outside 0..255 in {text!r}")
        return [channel / 255.0 for channel in channels]
    return _parse_hex(parts[0], where)


def _read_gpl(path: Path) -> list[list[float]]:
    """Parse a GIMP .gpl file into float colours, raising ValueError on a bad line."""
    colors: list[list[float]] = []
    header_seen = False
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        text = line.strip()
        if not text:
            continue
        if not header_seen:
            if text != _GPL_HEADER:
                raise ValueError(f"{path}: line {number}: expected {_GPL_HEADER!r} header")
            header_seen = True
            continue
        if text.startswith("#") or text.startswith(_GPL_KEYS):
            continue
        parts = text.split()
        if len(parts) < 3:
            raise ValueError(f"{path}: line {number}: expected 'R G B name', got {text!r}")
        try:
            channels = [int(part) for part in parts[:3]]
        except ValueError:
            raise ValueError(f"{path}: line {number}: invalid channel in {text!r}") from None
        if any(channel < 0 or channel > 255 for channel in channels):
            raise ValueError(f"{path}: line {number}: channel outside 0..255 in {text!r}")
        colors.append([channel / 255.0 for channel in channels])
    if not header_seen:
        raise ValueError(f"{path}: line 1: expected {_GPL_HEADER!r} header")
    return colors


def _check_file_size(path: Path) -> None:
    """Reject palette files larger than MAX_PALETTE_FILE_BYTES before reading them."""
    size = path.stat().st_size
    if size > MAX_PALETTE_FILE_BYTES:
        raise ValueError(
            f"{path}: palette file is {size} bytes, exceeds {MAX_PALETTE_FILE_BYTES} bytes"
        )


def _read_txt(path: Path) -> list[list[float]]:
    """Parse a Paint.NET / Lospec .txt palette: ";" comments, AARRGGBB or RRGGBB lines.

    Paint.NET writes eight hex digits per colour, alpha first (FFRRGGBB); Lospec's plain
    text export writes six (RRGGBB). The alpha channel of an eight-digit line is dropped,
    because a palette is RGB. Anything else on a line is a malformed colour.
    """
    _check_file_size(path)
    colors: list[list[float]] = []
    for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), start=1):
        text = line.strip()
        if not text or text.startswith(";"):
            continue
        match = _TXT_LINE.match(text)
        if match is None:
            raise ValueError(f"{path}: line {number}: invalid colour {text!r}")
        token = match.group(1)
        if len(token) == 8:
            token = token[2:]  # AARRGGBB: drop the alpha channel
        colors.append(_parse_hex(token, f"{path}: line {number}"))
    return colors


def _aco_color(space: int, components: tuple[int, ...]) -> list[float] | None:
    """Convert one .aco swatch to RGB floats; return None for an unsupported colour space."""
    if space == _ACO_RGB:
        return [value / 65535.0 for value in components[:3]]
    if space == _ACO_GRAY:
        # Adobe .aco grayscale is scaled 0..10000 (0 = black, 10000 = white).
        gray = min(components[0], 10000) / 10000.0
        return [gray, gray, gray]
    if space == _ACO_HSB:
        hue, saturation, brightness = (value / 65535.0 for value in components[:3])
        red, green, blue = colorsys.hsv_to_rgb(hue, saturation, brightness)
        return [red, green, blue]
    if space == _ACO_CMYK:
        # Adobe .aco CMYK stores ink coverage inverted: 0 = 100% ink, 65535 = 0% ink.
        cyan, magenta, yellow, key = (1.0 - value / 65535.0 for value in components[:4])
        return [(1.0 - cyan) * (1.0 - key), (1.0 - magenta) * (1.0 - key),
                (1.0 - yellow) * (1.0 - key)]
    return None  # Lab and the other spaces are skipped, not fatal


def _read_aco(path: Path) -> list[list[float]]:
    """Parse a binary Adobe .aco swatch file (version 1 or 2) into float colours.

    Both versions start with a big-endian version and entry count; every entry is a
    colour space id plus four 16-bit components, and version 2 appends a UTF-16BE name
    whose length is in characters. Entries in unsupported colour spaces are consumed
    and skipped.
    """
    _check_file_size(path)
    data = path.read_bytes()
    if len(data) < 4:
        raise ValueError(f"{path}: truncated .aco file ({len(data)} bytes)")
    version, count = struct.unpack_from(">HH", data, 0)
    if version not in (1, 2):
        raise ValueError(f"{path}: unsupported .aco version {version}")
    colors: list[list[float]] = []
    offset = 4
    for index in range(count):
        if offset + 10 > len(data):
            raise ValueError(f"{path}: truncated .aco entry {index + 1}")
        space = struct.unpack_from(">H", data, offset)[0]
        components = struct.unpack_from(">4H", data, offset + 2)
        offset += 10
        if version == 2:
            if offset + 2 > len(data):
                raise ValueError(f"{path}: truncated .aco entry {index + 1} name")
            name_length = struct.unpack_from(">H", data, offset)[0]
            offset += 2 + name_length * 2
            if offset > len(data):
                raise ValueError(f"{path}: truncated .aco entry {index + 1} name")
        rgb = _aco_color(space, components)
        if rgb is not None:
            colors.append(rgb)
    return colors


def _ase_color(model: str, values: tuple[float, ...]) -> list[float] | None:
    """Convert one .ase colour entry to RGB floats; return None for an unsupported model."""
    if model == "RGB":
        return [float(np.clip(value, 0.0, 1.0)) for value in values[:3]]
    if model == "Gray":
        gray = float(np.clip(values[0], 0.0, 1.0))
        return [gray, gray, gray]
    if model == "CMYK":
        cyan, magenta, yellow, key = (float(np.clip(v, 0.0, 1.0)) for v in values[:4])
        return [(1.0 - cyan) * (1.0 - key), (1.0 - magenta) * (1.0 - key),
                (1.0 - yellow) * (1.0 - key)]
    return None  # LAB and unknown models are skipped, not fatal


def _read_ase(path: Path) -> list[list[float]]:
    """Parse a binary Adobe .ase file: an ASEF header, then length-prefixed blocks.

    Only 0x0001 colour entries carry colours; group start/end blocks are skipped by
    their declared length. Each colour entry is a UTF-16BE name, a four-byte model
    ("RGB ", "Gray", "CMYK", "LAB ") and big-endian float32 components.
    """
    _check_file_size(path)
    data = path.read_bytes()
    if len(data) < 12 or data[:4] != _ASE_MAGIC:
        raise ValueError(f"{path}: not an .ase file (missing ASEF header)")
    block_count = struct.unpack_from(">I", data, 8)[0]
    colors: list[list[float]] = []
    offset = 12
    for index in range(block_count):
        if offset + 6 > len(data):
            raise ValueError(f"{path}: truncated .ase block {index + 1}")
        block_type, block_length = struct.unpack_from(">HI", data, offset)
        offset += 6
        if offset + block_length > len(data):
            raise ValueError(f"{path}: truncated .ase block {index + 1} data")
        if block_type == _ASE_COLOR_ENTRY:
            body = data[offset : offset + block_length]
            if len(body) < 2:
                raise ValueError(f"{path}: truncated .ase colour entry {index + 1}")
            name_length = struct.unpack_from(">H", body, 0)[0]
            pos = 2 + name_length * 2
            if pos + 4 > len(body):
                raise ValueError(f"{path}: truncated .ase colour entry {index + 1}")
            model = body[pos : pos + 4].decode("ascii", errors="replace").strip()
            count = _ASE_COMPONENTS.get(model)
            if count is not None:
                if pos + 4 + 4 * count > len(body):
                    raise ValueError(f"{path}: truncated .ase colour entry {index + 1}")
                values = struct.unpack_from(f">{count}f", body, pos + 4)
                if not all(math.isfinite(value) for value in values):
                    raise ValueError(
                        f"{path}: non-finite component in .ase colour entry {index + 1}"
                    )
                rgb = _ase_color(model, values)
                if rgb is not None:
                    colors.append(rgb)
        offset += block_length
    return colors


def _txt_text(p: Palette) -> str:
    """Render a palette in the Paint.NET .txt format: header, then FFRRGGBB lines."""
    lines = [_PAINTNET_HEADER]
    for red, green, blue in _to_rgb8(p):
        lines.append(f"FF{red:02X}{green:02X}{blue:02X}")
    return "\n".join(lines) + "\n"


def parse_lospec_slug(slug_or_url: str) -> str:
    """Return the lospec.com palette slug of a bare slug or a palette-list URL.

    Accepts "endesga-32" and "https://lospec.com/palette-list/endesga-32" (trailing
    slash allowed, http or https). The slug is strictly [a-z0-9-]+, and any host other
    than lospec.com is rejected, so a look-alike domain can never be fetched from.
    """
    if not isinstance(slug_or_url, str):
        raise ValueError(f"a Lospec slug or URL must be a string, got {slug_or_url!r}")
    text = slug_or_url.strip()
    if not text:
        raise ValueError("empty Lospec slug")
    if "://" in text or text.startswith(("lospec.com/", "www.lospec.com/")):
        url = text if "://" in text else f"https://{text}"
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").lower()
        if parts.scheme not in ("http", "https") or host not in _LOSPEC_HOSTS:
            raise ValueError(f"not a lospec.com palette URL: {slug_or_url!r}")
        match = _LOSPEC_PATH.match(parts.path)
        if match is None:
            raise ValueError(f"not a lospec.com palette-list URL: {slug_or_url!r}")
        slug = match.group(1)
    else:
        if "/" in text:
            raise ValueError(f"not a Lospec slug or lospec.com URL: {slug_or_url!r}")
        slug = text
    if not _LOSPEC_SLUG.match(slug):
        raise ValueError(f"invalid Lospec slug {slug!r}: expected [a-z0-9-]+")
    return slug


class _LospecRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow only HTTPS redirects kept on lospec.com; refuse any other target."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parts = urllib.parse.urlsplit(newurl)
        host = (parts.hostname or "").lower()
        if parts.scheme != "https" or host not in _LOSPEC_HOSTS:
            raise ValueError(
                f"refusing Lospec redirect to {newurl!r}: only https://lospec.com is allowed"
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_lospec_palette(slug_or_url: str, *, timeout: float = 10.0) -> tuple[str, Palette]:
    """Fetch one palette from lospec.com and return (name, float32 (K, 3) palette).

    The palette-list JSON of the slug is read through urllib with a proper User-Agent,
    an opener that refuses redirects off https://lospec.com, and a 512 Kio download cap;
    the document must hold a non-empty "name" and a "colors" list of hex strings. Network
    errors propagate from urlopen; malformed payloads raise ValueError.
    """
    slug = parse_lospec_slug(slug_or_url)
    url = f"{LOSPEC_BASE}/{slug}.json"
    request = urllib.request.Request(url, headers={"User-Agent": _LOSPEC_USER_AGENT})
    opener = urllib.request.build_opener(_LospecRedirectHandler())
    with opener.open(request, timeout=timeout) as response:
        payload = response.read(LOSPEC_MAX_BYTES + 1)
    if len(payload) > LOSPEC_MAX_BYTES:
        raise ValueError(f"{url}: palette JSON exceeds {LOSPEC_MAX_BYTES} bytes")
    try:
        document = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError(f"{url}: invalid JSON payload: {exc}") from None
    if not isinstance(document, dict):
        raise ValueError(f"{url}: expected a JSON object")
    name = document.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"{url}: missing palette name")
    colors = document.get("colors")
    if not isinstance(colors, list) or not all(isinstance(c, str) for c in colors):
        raise ValueError(f"{url}: missing 'colors' list of hex strings")
    if not MIN_COLORS <= len(colors) <= MAX_COLORS:
        raise ValueError(
            f"{url}: a palette needs {MIN_COLORS} to {MAX_COLORS} colours, got {len(colors)}"
        )
    try:
        palette = from_hex_list(colors)
    except ValueError as exc:
        raise ValueError(f"{url}: {exc}") from None
    return name, palette


def _gpl_text(p: Palette, name: str) -> str:
    """Render a palette in GIMP .gpl format."""
    rgb8 = _to_rgb8(p)
    lines = [_GPL_HEADER, f"Name: {name}", f"Columns: {min(len(rgb8), 16)}", "#"]
    for index, (red, green, blue) in enumerate(rgb8):
        lines.append(f"{red:3d} {green:3d} {blue:3d}\tColour {index + 1}")
    return "\n".join(lines) + "\n"


def load_palette(path: Path) -> Palette:
    """Load a palette from a .hex, .gpl, .txt, .aco or .ase file, by extension.

    Raises ValueError on malformed input or on fewer than MIN_COLORS usable colours,
    which is also how an .aco/.ase file whose swatches all sit in unsupported colour
    spaces is rejected.
    """
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".hex":
        colors = _read_hex(path)
    elif suffix == ".gpl":
        colors = _read_gpl(path)
    elif suffix == ".txt":
        colors = _read_txt(path)
    elif suffix == ".aco":
        colors = _read_aco(path)
    elif suffix == ".ase":
        colors = _read_ase(path)
    else:
        raise ValueError(f"{path}: unsupported palette format {path.suffix!r}")
    if not MIN_COLORS <= len(colors) <= MAX_COLORS:
        raise ValueError(
            f"{path}: a palette needs {MIN_COLORS} to {MAX_COLORS} colours, got {len(colors)}"
        )
    return np.array(colors, dtype=np.float32).reshape(-1, 3)


def save_palette(path: Path, p: Palette, name: str = "Lattice Dither") -> None:
    """Write a palette as .hex, .gpl or .txt (Paint.NET), chosen by the extension."""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".hex":
        text = "\n".join(hex_list(p)) + "\n"
    elif suffix == ".gpl":
        text = _gpl_text(p, name)
    elif suffix == ".txt":
        text = _txt_text(p)
    else:
        raise ValueError(f"{path}: unsupported palette format {path.suffix!r}")
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
