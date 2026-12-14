"""Tests for the Qt-free system font discovery of ``lattice.renderers.fonts``.

The module is what the glyph panels offer as a font list, so these tests pin three things: the
discovery rules on a controlled directory tree (a real machine's font set is not a fixture),
the shape of what is returned, and the fact that nothing here needs a toolkit.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from lattice.renderers import fonts

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def font_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the discovery at a temporary font tree and forget the real one."""
    root = tmp_path / "fonts"
    root.mkdir()
    monkeypatch.setattr(fonts, "_font_directories", lambda: (root,))
    fonts.clear_cache()
    yield root
    fonts.clear_cache()


def _touch(directory: Path, name: str) -> Path:
    """Create an empty file of the given name inside directory, subdirectories included."""
    target = directory / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"")
    return target


def test_returned_pairs_are_display_name_and_existing_path() -> None:
    """Every entry is a (name, path) pair of two non-empty strings naming a real file."""
    entries = fonts.list_system_fonts()
    assert isinstance(entries, tuple)
    for name, path in entries:
        assert isinstance(name, str) and name.strip(), (name, path)
        assert isinstance(path, str) and Path(path).is_file(), path
        assert Path(path).suffix.lower() in fonts.FONT_SUFFIXES


def test_monospace_faces_come_first() -> None:
    """The order is the module's own preference: mono before proportional, plainest first."""
    ranks = [fonts._mono_rank(Path(path).stem) for _, path in fonts.list_system_fonts()]
    assert ranks == sorted(ranks)


def test_default_mono_font_is_the_best_installed_monospace_face() -> None:
    """The default is the first monospace entry, or None when the system has none."""
    entries = fonts.list_system_fonts()
    expected = next(
        (path for _, path in entries if fonts._is_monospace(fonts._mono_rank(Path(path).stem))),
        None,
    )
    assert fonts.default_mono_font() == expected


def test_the_discovery_is_cached(font_tree: Path) -> None:
    """A second lookup does not walk the directories again."""
    entry = _touch(font_tree, "JetBrainsMono-Regular.ttf")
    assert fonts.list_system_fonts() == (("Jet Brains Mono Regular", str(entry)),)
    _touch(font_tree, "OtherMono-Regular.ttf")
    assert fonts.list_system_fonts() == (("Jet Brains Mono Regular", str(entry)),)
    fonts.clear_cache()
    assert len(fonts.list_system_fonts()) == 2


def test_preferred_families_are_ordered_and_regular_weights_come_first(font_tree: Path) -> None:
    """A preferred family outranks the rest, and its regular face outranks its bold one."""
    _touch(font_tree, "DisplayFace.ttf")
    _touch(font_tree, "DejaVuSansMono-Bold.ttf")
    _touch(font_tree, "DejaVuSansMono.ttf")
    _touch(font_tree, "JetBrainsMono-Italic.ttf")
    names = [name for name, _ in fonts.list_system_fonts()]
    assert names == [
        "Jet Brains Mono Italic",  # the most preferred family, even in its slanted weight
        "Deja Vu Sans Mono",  # the next family, regular face before bold
        "Deja Vu Sans Mono Bold",
        "Display Face",  # proportional, so last
    ]


def test_other_monospace_names_still_rank_before_proportional_faces(font_tree: Path) -> None:
    """A face merely named ...Mono is monospace, so it comes before a proportional face."""
    _touch(font_tree, "SomeMono-Regular.ttf")
    _touch(font_tree, "RadioGrotesk.ttf")
    assert fonts.default_mono_font().endswith("SomeMono-Regular.ttf")
    assert [name for name, _ in fonts.list_system_fonts()] == ["Some Mono Regular",
                                                              "Radio Grotesk"]


def test_a_system_without_monospace_has_no_default(font_tree: Path) -> None:
    """With only proportional faces installed, the default is None, not a wrong guess."""
    _touch(font_tree, "RadioGrotesk.ttf")
    assert fonts.default_mono_font() is None
    assert len(fonts.list_system_fonts()) == 1


def test_empty_system_returns_an_empty_tuple(font_tree: Path) -> None:
    """A machine with no font directory at all yields no entry and no error."""
    assert fonts.list_system_fonts() == ()
    assert fonts.default_mono_font() is None


def test_non_font_files_and_hidden_paths_are_skipped(font_tree: Path) -> None:
    """Only .ttf/.otf/.ttc regular files count, and a dot-directory is never walked."""
    _touch(font_tree, "Mono.ttf")
    _touch(font_tree, "notes.txt")
    _touch(font_tree, "Font.pfb")
    _touch(font_tree, ".hidden/HiddenMono.ttf")
    _touch(font_tree, ".DotMono.ttf")
    _touch(font_tree, "sub/Other.otf")
    assert [name for name, _ in fonts.list_system_fonts()] == ["Mono", "Other"]


def test_font_collections_are_discovered_like_single_faces(font_tree: Path) -> None:
    """A .ttc collection is a font file too: several faces in one file are still worth offering."""
    collection = _touch(font_tree, "Menlo.ttc")
    assert ".ttc" in fonts.FONT_SUFFIXES
    assert fonts.list_system_fonts() == (("Menlo", str(collection)),)
    assert fonts.default_mono_font() == str(collection)


def test_mono_names_match_on_word_boundaries_only(font_tree: Path) -> None:
    """Hack matches the Hack family, never 'Shackleton' or 'Hackney', which only share letters."""
    _touch(font_tree, "Shackleton.ttf")
    _touch(font_tree, "Hackney.ttf")
    _touch(font_tree, "Hack-Regular.ttf")
    unranked = len(fonts.MONO_FAMILIES) + 1
    assert fonts._mono_rank("Shackleton") == unranked
    assert fonts._mono_rank("Hackney") == unranked
    assert fonts._mono_rank("Hack-Regular") == fonts.MONO_FAMILIES.index("Hack")
    assert fonts.default_mono_font().endswith("Hack-Regular.ttf")
    assert [name for name, _ in fonts.list_system_fonts()] == [
        "Hack Regular", "Hackney", "Shackleton"]


def test_suffixes_are_matched_case_insensitively(font_tree: Path) -> None:
    """A .TTF installed by a Windows archive is still a font."""
    _touch(font_tree, "Consolas.TTF")
    assert fonts.list_system_fonts() == (("Consolas", str(font_tree / "Consolas.TTF")),)


def test_display_name_splits_camel_case_and_separators() -> None:
    """The display name is the file stem as words, never the raw stem."""
    assert fonts._display_name("DejaVuSansMono-Bold") == "Deja Vu Sans Mono Bold"
    assert fonts._display_name("jetbrains_mono.regular") == "jetbrains mono regular"
    assert fonts._display_name("Fraunces[SOFT,WONK]") == "Fraunces SOFT WONK"


def test_mono_rank_prefers_the_declared_order_then_the_name() -> None:
    """JetBrains Mono beats DejaVu Sans Mono, which beats an unnamed monospace face."""
    ranks = [fonts._mono_rank("JetBrainsMono-Regular"), fonts._mono_rank("DejaVuSansMono"),
             fonts._mono_rank("WeirdMonoFace"), fonts._mono_rank("RadioGrotesk")]
    assert ranks == sorted(ranks) and len(set(ranks)) == 4


def test_window_font_directories_are_used_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """On Windows the font directories are %WINDIR%\\Fonts and the per-user ones."""
    monkeypatch.setattr(fonts.sys, "platform", "win32")
    monkeypatch.setenv("WINDIR", "C:/Windows")
    monkeypatch.setenv("LOCALAPPDATA", "C:/Users/tester/AppData/Local")
    directories = fonts._font_directories()
    assert directories[0] == Path("C:/Windows/Fonts")
    assert Path("C:/Users/tester/AppData/Local/Microsoft/Windows/Fonts") in directories
    assert Path("/usr/share/fonts") not in directories


def test_window_font_directories_fall_back_without_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unset WINDIR/LOCALAPPDATA still names the standard Windows font directories."""
    monkeypatch.setattr(fonts.sys, "platform", "win32")
    monkeypatch.delenv("WINDIR", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    directories = fonts._font_directories()
    assert directories[0] == Path("C:/Windows/Fonts")
    assert Path.home() / "AppData/Local/Microsoft/Windows/Fonts" in directories


def test_posix_font_directories_include_the_user_ones(monkeypatch: pytest.MonkeyPatch) -> None:
    """On POSIX the user font directories are searched after the system one."""
    monkeypatch.setattr(fonts.sys, "platform", "linux")
    directories = fonts._font_directories()
    assert directories[0] == Path("/usr/share/fonts")
    assert Path.home() / ".local/share/fonts" in directories
    assert Path.home() / ".fonts" in directories


def test_xdg_data_directories_are_searched_on_posix(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """XDG_DATA_HOME and XDG_DATA_DIRS name font directories too (freedesktop, §9)."""
    monkeypatch.setattr(fonts.sys, "platform", "linux")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "share"))
    monkeypatch.setenv("XDG_DATA_DIRS", f"{tmp_path / 'extra'}{os.pathsep}/usr/share")
    directories = fonts._font_directories()
    assert tmp_path / "share" / "fonts" in directories
    assert tmp_path / "extra" / "fonts" in directories
    assert Path("/usr/share/fonts") in directories
    assert len(set(directories)) == len(directories), "a repeated directory is listed once"


def test_xdg_directories_are_discovered(
    font_tree: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A face installed under XDG_DATA_HOME reaches the list, like a system one."""
    share = tmp_path / "share"
    _touch(share / "fonts", "Iosevka-Regular.ttf")
    monkeypatch.setattr(fonts.sys, "platform", "linux")
    monkeypatch.setenv("XDG_DATA_HOME", str(share))
    monkeypatch.setenv("XDG_DATA_DIRS", str(font_tree.parent / "missing"))
    monkeypatch.setattr(fonts, "_font_directories",
                        lambda: (font_tree, share / "fonts"))
    fonts.clear_cache()
    assert [name for name, _ in fonts.list_system_fonts()] == ["Iosevka Regular"]


@pytest.mark.parametrize("failure", ["is_dir", "is_file"])
def test_unreadable_font_paths_never_crash(
    font_tree: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str
) -> None:
    """An OSError from the file system skips a path: a font list is never an error path."""
    _touch(font_tree, "Mono.ttf")
    locked = tmp_path / "locked"
    locked.mkdir()
    ghost = _touch(font_tree, "Ghost.ttf")
    directory, file = Path.is_dir, Path.is_file

    def guarded_is_dir(self: Path) -> bool:
        if self == locked:
            raise OSError("permission denied")
        return directory(self)

    def guarded_is_file(self: Path) -> bool:
        if self == ghost:
            raise OSError("permission denied")
        return file(self)

    monkeypatch.setattr(fonts, "_font_directories", lambda: (locked, font_tree))
    monkeypatch.setattr(Path, "is_dir", guarded_is_dir)
    monkeypatch.setattr(Path, "is_file", guarded_is_file)
    fonts.clear_cache()
    assert [name for name, _ in fonts.list_system_fonts()] == ["Mono"], failure


def test_importing_the_module_does_not_load_qt() -> None:
    """The engine must never pull a toolkit: the panel reads this list, Qt stays optional."""
    code = 'import lattice.renderers.fonts, sys; print("PySide6" in sys.modules)'
    done = subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert done.stdout.strip() == "False", done.stderr
