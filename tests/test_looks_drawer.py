"""Tests for the left Looks drawer and its integration in the studio (Lot C).

The drawer is a model/view pair: the 25 curated looks must be listed without a widget per
card, the family chips and the folded search must narrow the proxy, a click must load the
look and mark it active, and the inline save plus the user CRUD must hit a temporary user
directory. The responsive rule and the L shortcut are tested as the user meets them: below
1200 px the drawer and the inspector exclude each other, and the letter L must never steal
a keystroke from a text field.
"""

from __future__ import annotations

import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox

import lattice.window as window_module
from lattice.preset import to_json as preset_to_json
from lattice.ui.looks_catalog import save_user_look
from lattice.ui.looks_drawer import CARD_HEIGHT, CARD_WIDTH, DRAWER_WIDTH, LooksDrawer
from lattice.window import NARROW_STUDIO_WIDTH, MainWindow

EXPECTED_LOOKS = 63
FAMILY_COUNTS = {"arcade": 10, "print": 15, "terminal": 12, "tape": 11, "broken": 15}


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    """Return the shared offscreen QApplication."""
    app = QApplication.instance()
    return app if isinstance(app, QApplication) else QApplication([])


@pytest.fixture
def window(qapp: QApplication, tmp_path, monkeypatch) -> MainWindow:
    """Build a studio whose user look tier is an empty temporary directory."""
    monkeypatch.setattr(window_module, "user_looks_dir", lambda *args, **kwargs: tmp_path)
    built = MainWindow()
    built.resize(1400, 860)
    built.show()
    QApplication.processEvents()
    try:
        yield built
    finally:
        built.shutdown()
        built.close()
        built.deleteLater()
        QApplication.processEvents()


def _gradient(height: int = 32, width: int = 48) -> np.ndarray:
    """Return a deterministic float32 RGB gradient in [0, 1]."""
    ys, xs = np.mgrid[0:height, 0:width].astype(np.float32)
    u = xs / max(1, width - 1)
    v = ys / max(1, height - 1)
    return np.ascontiguousarray(
        np.stack([0.12 + 0.75 * u, 0.15 + 0.7 * v, 0.85 - 0.55 * u * v], axis=2),
        dtype=np.float32,
    )


def _row_of(drawer: LooksDrawer, look_id: str) -> int:
    """Return the proxy row of one look id, failing loudly when it is absent."""
    for row in range(drawer.proxy.rowCount()):
        entry = drawer.proxy.entry(row)
        if entry is not None and entry.id == look_id:
            return row
    raise AssertionError(f"look {look_id!r} is not in the filtered grid")


def test_the_drawer_lists_the_25_curated_looks(window: MainWindow) -> None:
    """The model and the proxy expose exactly the curated catalogue at start."""
    drawer = window.looks_drawer
    assert drawer.width() == DRAWER_WIDTH
    assert drawer.model.rowCount() == EXPECTED_LOOKS
    assert drawer.proxy.rowCount() == EXPECTED_LOOKS
    assert drawer.title_label.text()
    assert drawer.delegate.sizeHint is not None


def test_family_chips_filter_the_grid(window: MainWindow) -> None:
    """One chip at a time narrows the proxy to a single family."""
    drawer = window.looks_drawer
    for family, count in FAMILY_COUNTS.items():
        drawer.set_family(family)
        assert drawer.proxy.rowCount() == count, family
        assert all(drawer.proxy.entry(row).family == family for row in range(count))
        assert drawer.family_buttons[family].isChecked()
    drawer.set_family("all")
    assert drawer.proxy.rowCount() == EXPECTED_LOOKS


def test_search_reaches_names_aliases_and_folds_accents(window: MainWindow) -> None:
    """The search follows matches_query, aliases included, with no accent required."""
    drawer = window.looks_drawer
    drawer.search_edit.setText("riemersma")
    assert drawer.proxy.rowCount() == 1
    assert drawer.proxy.entry(0).name == "Floppy Quest"

    drawer.search_edit.setText("script slayer")
    names = {drawer.proxy.entry(row).name for row in range(drawer.proxy.rowCount())}
    assert names == {"Crimson Rite", "Acid Rite"}

    drawer.search_edit.setText("thermique")
    assert drawer.proxy.rowCount() == 1
    assert drawer.proxy.entry(0).name == "Thermal Ghost"

    drawer.search_edit.setText("does-not-exist")
    assert drawer.proxy.rowCount() == 0

    drawer.search_edit.clear()
    assert drawer.proxy.rowCount() == EXPECTED_LOOKS


def test_a_click_loads_the_look_then_an_edit_marks_it_modified(window: MainWindow) -> None:
    """A card click applies the look, and the first edit raises the modified badge."""
    drawer = window.looks_drawer
    drawer.set_family("all")
    drawer.search_edit.clear()
    QApplication.processEvents()

    entry = next(item for item in drawer.entries() if item.id == "pocket_green")
    row = _row_of(drawer, entry.id)
    index = drawer.proxy.index(row, 0)
    drawer.list_view.scrollTo(index)
    QApplication.processEvents()
    rect = drawer.list_view.visualRect(index)
    assert rect.width() == CARD_WIDTH and rect.height() == CARD_HEIGHT

    QTest.mouseClick(
        drawer.list_view.viewport(), Qt.MouseButton.LeftButton, pos=rect.center(),
    )
    QApplication.processEvents()

    assert window.current_mode() == entry.mode
    assert window.active_look_label.text() == entry.name
    assert drawer.delegate.active_look_id == entry.id
    assert not window.active_look_modified_badge.isVisible()

    window._on_dither_slider("brightness", 30)
    QApplication.processEvents()
    assert window.active_look_modified_badge.isVisible()


def test_inline_save_then_rename_duplicate_delete(
    window: MainWindow, tmp_path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The drawer saves without a modal, and the CRUD routes through the catalogue."""
    drawer = window.looks_drawer
    drawer.set_family("all")
    drawer.search_edit.clear()

    drawer.open_save_inline("My Look")
    assert drawer.save_form.isVisible()
    drawer.save_name_edit.setText("My Look")
    drawer.save_button.click()
    QApplication.processEvents()

    assert (tmp_path / "my_look.json").is_file()
    assert drawer.proxy.rowCount() == EXPECTED_LOOKS + 1
    assert window.active_look_label.text() == "My Look"
    assert drawer.delegate.active_look_id == "my_look"

    drawer.set_family("mine")
    assert drawer.proxy.rowCount() == 1
    drawer.set_family("all")

    saved = window._find_look_entry("my_look")
    assert saved is not None
    monkeypatch.setattr(
        QInputDialog, "getText",
        staticmethod(lambda *args, **kwargs: ("Renamed Look", True)),
    )
    window._rename_look_entry(saved)
    QApplication.processEvents()
    assert (tmp_path / "renamed_look.json").is_file()
    assert not (tmp_path / "my_look.json").exists()
    assert window.active_look_label.text() == "Renamed Look"

    renamed = window._find_look_entry("renamed_look")
    assert renamed is not None
    window._duplicate_look_entry(renamed)
    QApplication.processEvents()
    assert (tmp_path / "renamed_look_copy.json").is_file()

    monkeypatch.setattr(
        QMessageBox, "question",
        staticmethod(lambda *args, **kwargs: QMessageBox.StandardButton.Yes),
    )
    copy = window._find_look_entry("renamed_look_copy")
    assert copy is not None
    window._delete_look_entry(copy)
    QApplication.processEvents()
    assert not (tmp_path / "renamed_look_copy.json").exists()


def test_l_toggles_the_drawer_but_never_steals_typed_text(window: MainWindow) -> None:
    """L folds the drawer from the canvas, yet a focused field keeps the letter."""
    drawer = window.looks_drawer
    assert drawer.isVisible()

    window.canvas.setFocus()
    QApplication.processEvents()
    QTest.keyClick(window.canvas, Qt.Key.Key_L)
    QApplication.processEvents()
    assert not drawer.isVisible()
    assert window.looks_rail.isVisible()

    window.toggle_looks_drawer()
    QApplication.processEvents()
    assert drawer.isVisible()

    search = drawer.search_edit
    search.clear()
    search.setFocus()
    QApplication.processEvents()
    QTest.keyClick(search, Qt.Key.Key_L)
    QApplication.processEvents()
    assert search.text() == "l"
    assert drawer.isVisible()

    window.show_mode("glyph")
    QApplication.processEvents()
    inject = window.glyph_inject_edit
    inject.clear()
    inject.setFocus()
    QApplication.processEvents()
    QTest.keyClick(inject, Qt.Key.Key_L)
    QApplication.processEvents()
    assert inject.text() == "l"
    assert drawer.isVisible()


def test_narrow_window_excludes_the_drawer_and_the_inspector(window: MainWindow) -> None:
    """Below 1200 px one side panel at a time; above it both sit side by side."""
    from PySide6.QtGui import QFontInfo

    if not QFontInfo(window.font()).family():
        pytest.skip(
            "Qt offscreen on this platform has no font database "
            "(dummy 12 px/glyph metrics clamp the window above NARROW_STUDIO_WIDTH)"
        )
    drawer = window.looks_drawer
    window.resize(NARROW_STUDIO_WIDTH + 240, 860)
    QApplication.processEvents()
    assert drawer.isVisible()
    assert window.dock.isVisible()

    window.resize(1000, 760)
    QApplication.processEvents()
    assert not drawer.isVisible()
    assert window.looks_rail.isVisible()
    assert window.dock.isVisible()
    assert not window.actions["toggle_looks"].isChecked()

    window.looks_rail.click()
    QApplication.processEvents()
    assert drawer.isVisible()
    assert not window.dock.isVisible()
    assert window.actions["toggle_looks"].isChecked()

    window.resize(1400, 860)
    QApplication.processEvents()
    assert drawer.isVisible()
    assert window.dock.isVisible()


def test_the_catalogue_source_sets_the_drawer_source(window: MainWindow) -> None:
    """A real source reaches the thumbnail service with its revision and dpr."""
    window.set_source(_gradient())
    QApplication.processEvents()
    assert window.looks_drawer._source_revision == window._source_revision
    assert window.looks_drawer._source_dpr == pytest.approx(window.devicePixelRatioF())


# --- review fixes: identity by path, badge isolation, the L key after a card click ---


def test_a_user_look_named_like_a_curated_one_activates_the_user_one(
    window: MainWindow, tmp_path,
) -> None:
    """A user look named "Pocket Green" activates the user entry, never the curated one."""
    payload = json.loads(preset_to_json(window._current_preset()))
    saved = save_user_look("Pocket Green", payload, directory=tmp_path)
    window._reload_looks_catalogue()
    QApplication.processEvents()

    user_entry = window._find_entry_by_path(saved.path)
    assert user_entry is not None
    assert user_entry.id != "pocket_green", "the catalogue must renumber the user id"
    curated = window._find_look_entry("pocket_green")
    assert curated is not None
    assert curated.path.resolve() != user_entry.path.resolve()

    window._apply_look_entry(user_entry)
    QApplication.processEvents()

    assert window._active_look_id == user_entry.id
    assert window._active_look_id != "pocket_green"
    assert window.active_look_label.text() == "Pocket Green"
    assert window.looks_drawer.delegate.active_look_id == user_entry.id
    assert window.statusBar().currentMessage() == "Look: Pocket Green"


def test_crud_on_another_look_keeps_the_active_look_and_its_modified_badge(
    window: MainWindow, tmp_path,
) -> None:
    """Duplicate/update on another look must not clear the active look or its badge."""
    drawer = window.looks_drawer
    drawer.set_family("all")
    drawer.search_edit.clear()
    QApplication.processEvents()

    pocket = window._find_look_entry("pocket_green")
    assert pocket is not None
    window._apply_look_entry(pocket)
    QApplication.processEvents()
    assert window._active_look_id == "pocket_green"
    assert not window.active_look_modified_badge.isVisible()

    window.spec.brightness = 0.3
    window._mark_look_modified()
    QApplication.processEvents()
    assert window.active_look_modified_badge.isVisible()

    other = window._find_look_entry("crimson_rite")
    assert other is not None
    window._duplicate_look_entry(other)
    QApplication.processEvents()
    assert window._active_look_id == "pocket_green"
    assert window.active_look_modified_badge.isVisible()

    mine = next(entry for entry in drawer.entries() if entry.family == "mine")
    assert mine.path.parent == tmp_path
    window._update_look_entry(mine)
    QApplication.processEvents()
    assert window._active_look_id == "pocket_green"
    assert window.active_look_modified_badge.isVisible()
    assert mine.path.is_file()


def test_undo_after_applying_a_look_restores_the_previous_look_and_badge(
    window: MainWindow,
) -> None:
    """Undo after applying a look brings back exactly the previous look and badge."""
    pocket = window._find_look_entry("pocket_green")
    crimson = window._find_look_entry("crimson_rite")
    assert pocket is not None and crimson is not None

    window._apply_look_entry(pocket)
    QApplication.processEvents()
    window.spec.brightness = 0.4
    window._mark_look_modified()
    window._record_state()
    QApplication.processEvents()
    assert window.active_look_modified_badge.isVisible()

    window._apply_look_entry(crimson)
    QApplication.processEvents()
    assert window._active_look_id == "crimson_rite"
    assert not window.active_look_modified_badge.isVisible()

    assert window.undo() is True
    QApplication.processEvents()
    assert window._active_look_id == "pocket_green"
    assert window.active_look_label.text() == "Pocket Green"
    assert window.active_look_modified_badge.isVisible()


def test_l_toggles_the_drawer_even_after_a_click_on_a_card(window: MainWindow) -> None:
    """After a card click the list has focus; L must still reach the main window."""
    drawer = window.looks_drawer
    drawer.set_family("all")
    drawer.search_edit.clear()
    QApplication.processEvents()
    assert drawer.isVisible()

    entry = drawer.entries()[0]
    row = _row_of(drawer, entry.id)
    index = drawer.proxy.index(row, 0)
    rect = drawer.list_view.visualRect(index)
    QTest.mouseClick(
        drawer.list_view.viewport(), Qt.MouseButton.LeftButton, pos=rect.center(),
    )
    QApplication.processEvents()
    assert not window._is_text_field(QApplication.focusWidget())

    QTest.keyClick(drawer.list_view, Qt.Key.Key_L)
    QApplication.processEvents()
    assert not drawer.isVisible()
    assert window.looks_rail.isVisible()

    QTest.keyClick(window, Qt.Key.Key_L)
    QApplication.processEvents()
    assert drawer.isVisible()
