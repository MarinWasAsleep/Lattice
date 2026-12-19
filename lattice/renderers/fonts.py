"""Qt-free discovery of the fonts installed on the machine (Script Slayer, §9).

The glyph renderers can draw with any font the user has, but the panel needs a list to offer
and a sane default to fall back on. This module answers both questions from the file system
alone: no toolkit, no font server, no font *parsing* — a font is a ``.ttf``/``.otf``/``.ttc``
file under one of the platform's font directories, and its display name is its file stem, split
into readable words.

Monospace faces come first, in a fixed preference order (JetBrains Mono, DejaVu Sans Mono,
Liberation Mono, …): a glyph ramp is a grid of characters, and a proportional face moves the
advance width per glyph, which the cell geometry of ``glyph_ramp`` cannot honour. A family name
only matches whole words of a file stem, so ``Hack`` is found in ``HackNerdFont`` and never in
``Hackney`` or ``Shackleton``. Everything else follows, alphabetically, so an expressive
display face is still reachable.

The directories are the platform's own: ``XDG_DATA_HOME`` and ``XDG_DATA_DIRS`` (plus the two
classic user directories) on Linux and the other XDG platforms, ``%WINDIR%\\Fonts`` and
``%LOCALAPPDATA%\\Microsoft\\Windows\\Fonts`` on Windows. A directory that cannot be read is
skipped, never raised: a font list is a convenience, not a reason to fail a render.

Both lookups are ``lru_cache``d: a render must not walk ``/usr/share/fonts`` per frame, and the
set of installed fonts changes only between application runs.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Iterator
from functools import lru_cache
from pathlib import Path

FONT_SUFFIXES = (".ttf", ".otf", ".ttc")

# Crisp monospace faces, best first. The order is the product preference: a hinting-clean
# coding face renders a ramp legibly at a 4 px cell, a proportional face does not.
MONO_FAMILIES: tuple[str, ...] = (
    "JetBrains Mono",
    "DejaVu Sans Mono",
    "Liberation Mono",
    "Cascadia Mono",
    "Cascadia Code",
    "Hack",
    "Fira Code",
    "Fira Mono",
    "Ubuntu Mono",
    "Noto Sans Mono",
    "Consolas",
    "Adwaita Mono",
    "Source Code Pro",
    "IBM Plex Mono",
    "Roboto Mono",
    "Menlo",
    "Monaco",
    "Inconsolata",
    "Iosevka",
    "Space Mono",
    "PT Mono",
    "Courier New",
)
# Weight and slant words: a family's regular face is the better default than its bold one.
_VARIANTS = frozenset({
    "bold", "italic", "oblique", "light", "thin", "black", "medium", "semibold", "semilight",
    "extrabold", "extralight", "heavy", "book", "condensed", "expanded", "narrow", "retina",
})
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_SEPARATORS = re.compile(r"[-_.+,\s\[\](){}]+")
_ALNUM = re.compile(r"[^a-z0-9]+")


def _env_directories(variable: str) -> tuple[Path, ...]:
    """Return the non-empty directories of one PATH-style environment variable."""
    return tuple(Path(part) for part in os.environ.get(variable, "").split(os.pathsep)
                 if part.strip())


def _font_directories() -> tuple[Path, ...]:
    """Return the directories the platform installs fonts in, most standard first."""
    if sys.platform.startswith("win"):
        windir = os.environ.get("WINDIR") or "C:/Windows"
        local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return (Path(windir) / "Fonts", Path(local) / "Microsoft" / "Windows" / "Fonts")
    home = Path.home()
    data_home = Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share")
    directories = [
        Path("/usr/share/fonts"),
        Path("/usr/local/share/fonts"),
        *(directory / "fonts" for directory in _env_directories("XDG_DATA_DIRS")),
        data_home / "fonts",
        home / ".local" / "share" / "fonts",
        home / ".fonts",
    ]
    return tuple(dict.fromkeys(directories))  # XDG_DATA_DIRS usually names /usr/share too


def _display_name(stem: str) -> str:
    """Return a file stem as readable words: ``DejaVuSansMono`` -> ``Deja Vu Sans Mono``."""
    words = _SEPARATORS.sub(" ", _CAMEL.sub(" ", stem)).strip()
    return " ".join(words.split()) or stem


def _normalise(text: str) -> str:
    """Return text reduced to lowercase alphanumerics, for name matching."""
    return _ALNUM.sub("", text.lower())


def _words(text: str) -> tuple[str, ...]:
    """Return text as its lowercase alphanumeric words, in order.

    Both a family name and a file stem go through ``_display_name`` first, so they are split on
    the very same boundaries — ``JetBrainsMono`` and ``JetBrains Mono`` both give
    ``("jet", "brains", "mono")`` — which is what makes word matching below meaningful.
    """
    return tuple(word for word in (_normalise(part) for part in _display_name(text).split())
                 if word)


def _contains_phrase(words: tuple[str, ...], phrase: tuple[str, ...]) -> bool:
    """Return True when phrase is a run of whole words of words, never part of one."""
    size = len(phrase)
    return bool(size) and any(
        words[start : start + size] == phrase for start in range(len(words) - size + 1)
    )


def _named_monospace(word: str) -> bool:
    """Return True when one word names a monospace face: ``mono``, ``monospace``, ``…Mono``."""
    return word in ("mono", "monospace") or word.endswith("mono")


def _mono_rank(stem: str) -> int:
    """Return how much a file stem is preferred: lower is a crisper monospace face.

    A preferred family only counts when its own words match the stem's words on token
    boundaries: ``Hack`` matches ``HackNerdFont-Regular`` and never ``Shackleton`` or
    ``Hackney``, whose names merely contain the same letters.
    """
    words = _words(stem)
    for index, family in enumerate(MONO_FAMILIES):
        if _contains_phrase(words, _words(family)):
            return index
    if any(_named_monospace(word) for word in words):
        return len(MONO_FAMILIES)
    return len(MONO_FAMILIES) + 1


def _variant_rank(stem: str) -> int:
    """Return 0 for a family's regular face and 1 for a weight or slant of it."""
    words = {_normalise(word) for word in _display_name(stem).split()}
    return 1 if words & _VARIANTS else 0


def _is_monospace(rank: int) -> bool:
    """Return True when a mono rank names a monospace face, preferred or merely named so."""
    return rank <= len(MONO_FAMILIES)


def _walk(directory: Path) -> Iterator[Path]:
    """Yield every path under directory, ending quietly where the file system refuses.

    ``rglob`` raises in the middle of its own iteration when a subdirectory cannot be read, so
    the loop is guarded rather than the call: the paths found before the refusal are still
    offered, and an unreadable font directory never fails a render.
    """
    try:
        yield from directory.rglob("*")
    except OSError:  # pragma: no cover - depends on the machine's permissions
        return


def _is_font_file(directory: Path, path: Path) -> bool:
    """Return True for a non-hidden font file of the directory being walked."""
    if any(part.startswith(".") for part in path.relative_to(directory).parts):
        return False  # a dot-directory or dot-file: font caches keep staging copies there
    if path.suffix.lower() not in FONT_SUFFIXES:
        return False
    try:
        return path.is_file()
    except OSError:  # a file the process cannot stat is not offered
        return False


def _candidates() -> list[Path]:
    """Return every font file of the font directories, sorted, hidden paths skipped.

    A directory the process cannot read (a stale mount, someone else's home) is skipped rather
    than raised: the list is a convenience, and a render must not fail over an unreadable font
    directory.
    """
    found: list[Path] = []
    for directory in _font_directories():
        try:
            if not directory.is_dir():
                continue
        except OSError:  # pragma: no cover - depends on the machine's permissions
            continue
        found.extend(path for path in _walk(directory) if _is_font_file(directory, path))
    return sorted(found)


@lru_cache(maxsize=1)
def _entries() -> tuple[tuple[int, str, str], ...]:
    """Return (mono rank, display name, path) of every installed font, best first."""
    seen: set[str] = set()
    entries: list[tuple[int, int, str, str]] = []
    for path in _candidates():
        try:
            identity = os.path.realpath(path)
        except OSError:  # pragma: no cover - a path that cannot be resolved is not a font
            continue
        if identity in seen:
            continue
        seen.add(identity)
        rank = _mono_rank(path.stem)
        entries.append((rank, _variant_rank(path.stem), _display_name(path.stem), str(path)))
    entries.sort(key=lambda entry: (entry[0], entry[1], len(entry[2]), entry[2].lower()))
    return tuple((rank, name, str(path)) for rank, _, name, path in entries)


def list_system_fonts() -> tuple[tuple[str, str], ...]:
    """Return (display name, path) of every installed font, monospace faces first."""
    return tuple((name, path) for _, name, path in _entries())


def default_mono_font() -> str | None:
    """Return the path of the best installed monospace font, or None when there is none."""
    for rank, _, path in _entries():
        if _is_monospace(rank):
            return path
    return None


def clear_cache() -> None:
    """Forget the discovered fonts, so the next lookup scans the directories again."""
    _entries.cache_clear()


__all__ = ["FONT_SUFFIXES", "MONO_FAMILIES", "clear_cache", "default_mono_font",
           "list_system_fonts"]
