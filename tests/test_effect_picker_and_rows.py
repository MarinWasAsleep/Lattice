"""Tests of the Glitch effect picker popover, the upgraded effect cards and the angle fix."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PySide6.QtCore import QByteArray, QMimeData, QPoint, QPointF, Qt
from PySide6.QtGui import QDropEvent, QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QApplication, QComboBox, QToolButton

import lattice.effects  # noqa: F401
from lattice.modes.glitch.effect_rows import (
    NO_MASK,
    QUICK_ANGLES,
    SLOT_MIME,
    EffectCard,
    EffectRows,
    key_params,
)
from lattice.modes.glitch.stack import EffectStack
from lattice.pipeline import PipelineSpec
from lattice.registry import get_effect, list_effects
from lattice.ui.effect_picker import (
    ANALOGUE,
    DISTORTION,
    EFFECT_CATALOGUE,
    FAMILIES,
    HALFTONE,
    OTHER,
    EffectPickerPopover,
    catalogue,
    description_of,
    family_of,
)
from lattice.ui.inspector import Switch
from lattice.ui.mutate import (
    FREE_ANGLES,
    _mutate_effect_params,
    _randomize_effect_params,
    randomize_glitch,
)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    """Return the shared offscreen QApplication."""
    app = QApplication.instance()
    return app if isinstance(app, QApplication) else QApplication([])


@pytest.fixture
def picker(qapp: QApplication) -> EffectPickerPopover:
    """Return a shown popover with the full catalogue."""
    widget = EffectPickerPopover()
    widget.show()
    QApplication.processEvents()
    try:
        yield widget
    finally:
        widget.close()
        widget.deleteLater()
        QApplication.processEvents()


@pytest.fixture
def rows(qapp: QApplication) -> EffectRows:
    """Return a shown stack of cards over an empty stack."""
    widget = EffectRows()
    widget.show()
    QApplication.processEvents()
    try:
        yield widget
    finally:
        widget.close()
        widget.deleteLater()
        QApplication.processEvents()


def _three_effects() -> EffectStack:
    """Return a stack of three effects, enough for the reorder bounds to mean something."""
    stack = EffectStack()
    stack.add("noise", {"amount": 0.2})
    stack.add("pixel_sort", {"direction": "angle", "angle": 30.0})
    stack.add("scanlines", {"darkness": 0.4})
    return stack


def _release(widget: EffectCard) -> None:
    """Send a left-button release to a row, as a real click would."""
    point = QPointF(4.0, 4.0)
    event = QMouseEvent(
        QMouseEvent.Type.MouseButtonRelease,
        point,
        point,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    widget.mouseReleaseEvent(event)  # type: ignore[arg-type]


# --- 1. the catalogue --------------------------------------------------------------


def test_catalogue_covers_every_registered_effect() -> None:
    """Every effect of the registry is listed once, described, and in a family."""
    registered = [info.id for info in list_effects()]
    entries = catalogue()
    assert sorted(entry.id for entry in entries) == sorted(registered)
    assert len(entries) == len(registered)
    for entry in entries:
        assert entry.description.strip(), f"{entry.id} has no description"
        assert len(entry.description) < 100, f"{entry.id} description is not one line"
        assert entry.family, f"{entry.id} has no family"
        assert entry.name


def test_the_import_time_snapshot_matches_the_live_catalogue() -> None:
    """The module constant is the same catalogue the popover rebuilds, not a stale copy."""
    assert [entry.id for entry in EFFECT_CATALOGUE] == [entry.id for entry in catalogue()]
    assert all(isinstance(entry.description, str) for entry in EFFECT_CATALOGUE)


def test_the_families_are_the_four_creative_ones() -> None:
    """The declared families hold the effects the specification grouped them into."""
    by_id = {entry.id: entry for entry in catalogue()}
    assert [family for family, _ids in FAMILIES] == [ANALOGUE, DISTORTION, "Colour & light",
                                                     HALFTONE]
    assert [by_id[effect_id].family for effect_id in ("ntsc", "crt", "scanlines", "noise")] == \
        [ANALOGUE] * 4
    assert by_id["pixel_sort"].family == DISTORTION
    assert by_id["halftone_cmyk"].family == HALFTONE
    # Every declared id is registered, so the catalogue never promises a missing effect.
    declared = [effect_id for _family, ids in FAMILIES for effect_id in ids]
    assert sorted(declared) == sorted(by_id)


def test_an_unknown_effect_gets_the_plugins_family_and_a_line() -> None:
    """A plugin effect outside the table still lands somewhere with a real description."""
    assert family_of("some_plugin_effect") == OTHER
    assert OTHER not in [family for family, _ids in FAMILIES]
    assert description_of("some_plugin_effect").strip()
    assert description_of("ntsc").startswith("Broadcast tape look")


# --- 2. the picker popover ---------------------------------------------------------


def test_popover_lists_every_effect_with_a_bold_name_and_a_description(
    picker: EffectPickerPopover,
) -> None:
    """One row per registered effect, each with a visible description label."""
    assert len(picker.rows) == len(list_effects())
    assert [entry.id for entry in picker.entries()] == [entry.id for entry in catalogue()]
    for row in picker.rows:
        assert row.name_label.text().strip()
        assert row.description_label.text().strip()
        assert row.name_label.font().bold()
        assert row.description_label.objectName() == "effect_picker_description"


def test_popover_shows_the_family_headers_in_order(picker: EffectPickerPopover) -> None:
    """The four families appear as headers above their effects, in the declared order."""
    headers = [family for family, _ids in FAMILIES]
    assert [header.text() for header in picker._headers.values()] == [
        family.upper() for family in headers
    ]
    for header in picker._headers.values():
        assert header.objectName() == "effect_picker_category"
        assert header.isVisible()


def test_search_field_is_named_placeholder_and_cleared_on_open(
    picker: EffectPickerPopover, qapp: QApplication
) -> None:
    """The bar is the documented #effect_picker_search and it gets the focus on open."""
    assert picker.search.objectName() == "effect_picker_search"
    assert picker.search.placeholderText() == "Search effects..."
    anchor = QToolButton()
    anchor.setText("add")
    anchor.show()
    QApplication.processEvents()
    try:
        picker.search.setText("noise")
        picker.open_for(anchor)
        QApplication.processEvents()
        assert picker.isVisible()
        assert picker.search.text() == ""
        assert picker.search.hasFocus()
        assert len(picker.visible_entries()) == len(list_effects())
    finally:
        anchor.close()
        anchor.deleteLater()
        QApplication.processEvents()


def test_search_narrows_live_by_name_id_family_and_description(
    picker: EffectPickerPopover,
) -> None:
    """The filter matches the four fields of an entry and hides everything else at once."""
    total = len(picker.visible_entries())
    picker.search.setText("curved")
    QApplication.processEvents()
    assert [entry.id for entry in picker.visible_entries()] == ["crt"]

    picker.search.setText("halftone_cmyk")
    QApplication.processEvents()
    assert [entry.id for entry in picker.visible_entries()] == ["halftone_cmyk"]

    picker.search.setText("analogue")
    QApplication.processEvents()
    assert [entry.id for entry in picker.visible_entries()] == [
        "ntsc", "crt", "scanlines", "noise", "film_grain"
    ]

    picker.search.setText("noise")
    QApplication.processEvents()
    narrowed = [entry.id for entry in picker.visible_entries()]
    assert "noise" in narrowed and "ntsc" in narrowed
    assert len(narrowed) < total

    picker.search.setText("  ")
    QApplication.processEvents()
    assert len(picker.visible_entries()) == total


def test_a_search_without_a_match_hides_every_header(picker: EffectPickerPopover) -> None:
    """An empty result says so and leaves no empty family header behind."""
    picker.search.setText("zzzz-nothing")
    QApplication.processEvents()
    assert picker.visible_entries() == []
    assert all(not header.isVisible() for header in picker._headers.values())
    assert picker._empty.isVisible()


def test_clicking_an_entry_emits_the_effect_id_and_closes(picker: EffectPickerPopover) -> None:
    """A click on a row announces its id once and closes the popover."""
    chosen: list[str] = []
    picker.effect_chosen.connect(chosen.append)
    row = picker.row_for("wipe")
    assert row is not None
    _release(row)
    QApplication.processEvents()
    assert chosen == ["wipe"]
    assert not picker.isVisible()


def test_escape_closes_the_popover(picker: EffectPickerPopover) -> None:
    """Escape folds the popover without choosing anything."""
    chosen: list[str] = []
    picker.effect_chosen.connect(chosen.append)
    event = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Escape,
                      Qt.KeyboardModifier.NoModifier)
    picker.keyPressEvent(event)
    QApplication.processEvents()
    assert not picker.isVisible()
    assert chosen == []


def test_open_for_places_the_popover_under_its_anchor(
    picker: EffectPickerPopover, qapp: QApplication
) -> None:
    """The popover opens below the button it is attached to, never on top of it."""
    anchor = QToolButton()
    anchor.setText("+ Add effect")
    anchor.move(40, 60)
    anchor.show()
    QApplication.processEvents()
    try:
        picker.open_for(anchor)
        QApplication.processEvents()
        assert picker.isVisible()
        assert picker.y() >= anchor.mapToGlobal(anchor.rect().bottomLeft()).y()
        assert picker.width() >= anchor.width()
    finally:
        anchor.close()
        anchor.deleteLater()
        QApplication.processEvents()


# --- 3. the effect cards -----------------------------------------------------------


def test_cards_keep_the_existing_public_api(rows: EffectRows) -> None:
    """load, set_mode_color, .cards, and the three original signals still behave."""
    params: list[tuple[int, dict]] = []
    enabled: list[tuple[int, bool]] = []
    removed: list[int] = []
    rows.params_changed.connect(lambda i, p: params.append((i, p)))
    rows.enabled_changed.connect(lambda i, on: enabled.append((i, on)))
    rows.remove_requested.connect(removed.append)

    stack = _three_effects()
    rows.load(stack)
    QApplication.processEvents()
    assert isinstance(rows.cards, list) and len(rows.cards) == 3
    assert all(isinstance(card, EffectCard) for card in rows.cards)

    rows.set_mode_color("glitch")
    assert rows.findChildren(Switch)[0].on_color.name() == "#e36bff"

    rows.cards[0].switch.setChecked(False)
    QApplication.processEvents()
    assert enabled == [(0, False)]

    slider = rows.cards[2].editors()["darkness"].slider
    assert slider is not None
    slider.box.setValue(slider.box.maximum())
    QApplication.processEvents()
    assert params and params[-1][0] == 2 and "darkness" in params[-1][1]

    rows.cards[1].remove.click()
    QApplication.processEvents()
    assert removed == [1]


def test_an_empty_stack_shows_the_empty_label_and_no_card(rows: EffectRows) -> None:
    """No slot means no card and the hint the inspector has always shown."""
    rows.load(EffectStack())
    QApplication.processEvents()
    assert rows.cards == []
    assert rows._empty.isVisible()


def test_programmatic_loads_do_not_re_announce_themselves(rows: EffectRows) -> None:
    """Filling the cards must never emit a change back to the window."""
    seen: list[tuple] = []
    rows.params_changed.connect(lambda i, p: seen.append(("params", i)))
    rows.enabled_changed.connect(lambda i, on: seen.append(("enabled", i)))
    rows.mask_changed.connect(lambda i, m: seen.append(("mask", i)))
    rows.load(_three_effects(), mask_ids=["big", "small"])
    QApplication.processEvents()
    assert seen == []


def test_up_and_down_arrows_emit_the_neighbour_index(rows: EffectRows) -> None:
    """The compact arrows move one place and disable themselves at the bounds."""
    moves: list[tuple[int, int]] = []
    rows.move_requested.connect(lambda src, dst: moves.append((src, dst)))
    rows.load(_three_effects())
    QApplication.processEvents()

    first, middle, last = rows.cards
    assert (first.up.objectName(), first.down.objectName()) == (
        "effect_card_up", "effect_card_down"
    )
    assert not first.up.isEnabled()
    assert not last.down.isEnabled()
    assert first.down.isEnabled() and middle.up.isEnabled()

    middle.up.click()
    middle.down.click()
    last.up.click()
    first.up.click()
    QApplication.processEvents()
    assert moves == [(1, 0), (1, 2), (2, 1)]


def test_a_drop_of_another_card_emits_move_requested(rows: EffectRows) -> None:
    """Dragging card 0 onto card 1 asks the stack to move slot 0 to index 1."""
    moves: list[tuple[int, int]] = []
    rows.move_requested.connect(lambda src, dst: moves.append((src, dst)))
    rows.load(_three_effects())
    QApplication.processEvents()
    target = rows.cards[1]
    assert target.acceptDrops()

    payload = QMimeData()
    payload.setData(SLOT_MIME, QByteArray(b"0"))
    event = QDropEvent(QPointF(4, 4), Qt.DropAction.MoveAction, payload,
                       Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    target.dropEvent(event)
    QApplication.processEvents()
    assert moves == [(0, 1)]
    assert EffectCard.payload_index(payload) == 0


def test_a_drop_is_ignored_without_the_slot_payload(rows: EffectRows) -> None:
    """A drop of something else, or of the card itself, moves nothing."""
    moves: list[tuple[int, int]] = []
    rows.move_requested.connect(lambda src, dst: moves.append((src, dst)))
    rows.load(_three_effects())
    QApplication.processEvents()

    foreign = QMimeData()
    foreign.setText("hello")
    rows.cards[1].dropEvent(
        QDropEvent(QPointF(4, 4), Qt.DropAction.MoveAction, foreign,
                   Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    )
    own = QMimeData()
    own.setData(SLOT_MIME, QByteArray(b"1"))
    rows.cards[1].dropEvent(
        QDropEvent(QPointF(4, 4), Qt.DropAction.MoveAction, own,
                   Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    )
    garbage = QMimeData()
    garbage.setData(SLOT_MIME, QByteArray(b"not-an-index"))
    QApplication.processEvents()
    assert moves == []
    assert EffectCard.payload_index(foreign) is None
    assert EffectCard.payload_index(garbage) is None


def _mouse(
    kind: QMouseEvent.Type, local: QPointF, global_pos: QPointF | None = None,
) -> QMouseEvent:
    """Build a left-button mouse event at local, with global_pos as global position."""
    point = global_pos if global_pos is not None else local
    return QMouseEvent(kind, local, point, Qt.MouseButton.LeftButton,
                       Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)


def _card_point(card: EffectCard, fy: float) -> QPoint:
    """Return a global point at the horizontal centre and fy fraction of card."""
    top_left = card.mapToGlobal(QPoint(0, 0))
    return QPoint(top_left.x() + card.width() // 2, top_left.y() + int(card.height() * fy))


def _loaded_rows(rows: EffectRows) -> list[tuple[int, int]]:
    """Load three effects with real geometry and collect the move requests."""
    moves: list[tuple[int, int]] = []
    rows.move_requested.connect(lambda src, dst: moves.append((src, dst)))
    rows.load(_three_effects())
    rows.resize(420, 520)
    QApplication.processEvents()
    return moves


def _start_drag_from_grip(card: EffectCard) -> None:
    """Press the grip and move past the drag distance, as a real drag would."""
    card.handle.mousePressEvent(_mouse(QMouseEvent.Type.MouseButtonPress, QPointF(2.0, 4.0)))
    card.handle.mouseMoveEvent(_mouse(QMouseEvent.Type.MouseMove, QPointF(80.0, 4.0)))


def test_the_grip_arms_a_direct_drag_only_once_the_pointer_moves(rows: EffectRows) -> None:
    """The grip is an open-hand grip; past the drag distance it lifts the card directly."""
    rows.load(_three_effects())
    rows.resize(420, 520)
    QApplication.processEvents()
    card = rows.cards[0]
    assert card.handle.text() == "⋮⋮"
    assert card.handle.cursor().shape() == Qt.CursorShape.OpenHandCursor
    assert card.name.cursor().shape() == Qt.CursorShape.OpenHandCursor
    started: list[int] = []
    card.handle.drag_requested.connect(lambda: started.append(card.index))

    card.handle.mousePressEvent(_mouse(QMouseEvent.Type.MouseButtonPress, QPointF(2.0, 4.0)))
    card.handle.mouseMoveEvent(_mouse(QMouseEvent.Type.MouseMove, QPointF(4.0, 4.0)))
    assert started == [] and not card._drag_active, "a 2 px move must stay a click"
    card.handle.mouseMoveEvent(_mouse(QMouseEvent.Type.MouseMove, QPointF(60.0, 4.0)))
    assert started == [0]
    assert card._drag_active and card.property("dragging") is True
    card.cancel_drag()
    QApplication.processEvents()
    assert card.property("dragging") is False


def test_direct_drag_from_the_grip_moves_the_card_below_the_next(rows: EffectRows) -> None:
    """Dragging card 0 onto the lower half of card 1 emits move_requested(0, 1)."""
    moves = _loaded_rows(rows)
    card, other = rows.cards[0], rows.cards[1]

    _start_drag_from_grip(card)
    assert card._drag_active and card.property("dragging") is True
    assert card.handle.cursor().shape() == Qt.CursorShape.ClosedHandCursor
    assert rows._indicator.isVisible()

    target = _card_point(other, 0.75)  # lower half of card 1: insert below it
    card.mouseMoveEvent(_mouse(QMouseEvent.Type.MouseMove, QPointF(0, 0), QPointF(target)))
    # layout: _empty, card0, card1, card2; the line below card1 sits at index 3
    assert rows._layout.indexOf(rows._indicator) == 3

    card.mouseReleaseEvent(
        _mouse(QMouseEvent.Type.MouseButtonRelease, QPointF(0, 0), QPointF(target))
    )
    QApplication.processEvents()
    assert moves == [(0, 1)]
    assert card.property("dragging") is False
    assert card.handle.cursor().shape() == Qt.CursorShape.OpenHandCursor
    assert not rows._indicator.isVisible()
    assert rows._drag_card is None


def test_direct_drag_from_the_title_moves_the_card_to_the_top(rows: EffectRows) -> None:
    """The card title is a drag surface: dragging card 2 above card 0 emits (2, 0)."""
    moves = _loaded_rows(rows)
    card, first = rows.cards[2], rows.cards[0]

    press = _card_point(card, 0.2)
    assert card.eventFilter(
        card.name, _mouse(QMouseEvent.Type.MouseButtonPress, QPointF(10, 4), QPointF(press))
    ) is True
    assert card._press_global is not None and not card._drag_active

    target = _card_point(first, 0.25)  # upper half of card 0: insert above it
    card.eventFilter(
        card.name, _mouse(QMouseEvent.Type.MouseMove, QPointF(10, 4), QPointF(target))
    )
    assert card._drag_active and card.property("dragging") is True
    assert rows._layout.indexOf(rows._indicator) == 1  # above card 0, after _empty

    card.eventFilter(
        card.name, _mouse(QMouseEvent.Type.MouseButtonRelease, QPointF(10, 4), QPointF(target))
    )
    QApplication.processEvents()
    assert moves == [(2, 0)]
    assert not card._drag_active
    assert not rows._indicator.isVisible()


def test_direct_drag_from_the_free_header_space_moves_the_card_down(rows: EffectRows) -> None:
    """The empty part of the header bar drags too (here the left margin of the card)."""
    moves = _loaded_rows(rows)
    card, last = rows.cards[1], rows.cards[2]
    top_left = card.mapToGlobal(QPoint(0, 0))
    press = QPoint(top_left.x() + 2, top_left.y() + 4)

    card.mousePressEvent(
        _mouse(QMouseEvent.Type.MouseButtonPress, QPointF(2, 4), QPointF(press))
    )
    assert card._press_global is not None and not card._drag_active

    target = _card_point(last, 0.75)  # lower half of the last card: insert below it
    card.mouseMoveEvent(_mouse(QMouseEvent.Type.MouseMove, QPointF(2, 4), QPointF(target)))
    assert card._drag_active
    assert rows._layout.indexOf(rows._indicator) == 4  # after card 2

    card.mouseReleaseEvent(
        _mouse(QMouseEvent.Type.MouseButtonRelease, QPointF(2, 4), QPointF(target))
    )
    QApplication.processEvents()
    assert moves == [(1, 2)]


def test_a_click_on_the_header_without_a_move_does_not_drag(rows: EffectRows) -> None:
    """A press and release under the drag distance moves nothing and shows no line."""
    moves = _loaded_rows(rows)
    card = rows.cards[0]
    press = _card_point(card, 0.2)
    card.eventFilter(
        card.name, _mouse(QMouseEvent.Type.MouseButtonPress, QPointF(10, 4), QPointF(press))
    )
    slightly = QPoint(press.x() + 1, press.y())
    card.eventFilter(
        card.name, _mouse(QMouseEvent.Type.MouseMove, QPointF(11, 4), QPointF(slightly))
    )
    assert not card._drag_active
    card.eventFilter(
        card.name,
        _mouse(QMouseEvent.Type.MouseButtonRelease, QPointF(11, 4), QPointF(slightly)),
    )
    QApplication.processEvents()
    assert moves == []
    assert not rows._indicator.isVisible()


def test_escape_cancels_the_direct_drag_without_moving(rows: EffectRows) -> None:
    """Escape anywhere during the drag cancels it: no move, no line, cursors restored."""
    moves = _loaded_rows(rows)
    card = rows.cards[0]
    _start_drag_from_grip(card)
    assert card._drag_active

    escape = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
    assert rows.eventFilter(rows, escape) is True
    assert not card._drag_active
    assert card.property("dragging") is False
    assert not rows._indicator.isVisible()
    assert rows._drag_card is None
    assert card.handle.cursor().shape() == Qt.CursorShape.OpenHandCursor

    card.mouseReleaseEvent(_mouse(QMouseEvent.Type.MouseButtonRelease, QPointF(80, 4)))
    QApplication.processEvents()
    assert moves == []


def test_escape_on_the_card_cancels_its_own_drag(rows: EffectRows) -> None:
    """The card's keyPressEvent also cancels a running drag on Escape."""
    moves = _loaded_rows(rows)
    card = rows.cards[1]
    _start_drag_from_grip(card)
    assert card._drag_active
    card.keyPressEvent(
        QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
    )
    assert not card._drag_active and moves == []


def test_the_insertion_line_follows_the_hovered_half_and_the_mode_colour(
    rows: EffectRows,
) -> None:
    """Upper half means above the card, lower half below it; the line is 2 px of accent."""
    _loaded_rows(rows)
    rows.set_mode_color("glitch")
    assert "#E36BFF" in rows._indicator.styleSheet()
    assert rows._indicator.maximumHeight() == 2

    card = rows.cards[0]
    _start_drag_from_grip(card)
    assert card._drag_active

    upper = _card_point(rows.cards[1], 0.25)
    card.mouseMoveEvent(_mouse(QMouseEvent.Type.MouseMove, QPointF(0, 0), QPointF(upper)))
    assert rows._layout.indexOf(rows._indicator) == 2  # above card 1

    lower = _card_point(rows.cards[1], 0.75)
    card.mouseMoveEvent(_mouse(QMouseEvent.Type.MouseMove, QPointF(0, 0), QPointF(lower)))
    assert rows._layout.indexOf(rows._indicator) == 3  # below card 1
    card.cancel_drag()
    QApplication.processEvents()


def test_expand_reveals_every_parameter_of_the_effect(rows: EffectRows) -> None:
    """Pixel sort unfolds to its whole parameter set, angle direction included."""
    rows.load(_three_effects())
    QApplication.processEvents()
    card = rows.cards[1]
    assert card.expand.objectName() == "effect_card_expand"
    assert card.expand.toolTip() == "Show all settings"
    assert card.expand.text() == "▸"
    assert not card.details.isVisibleTo(card)

    card.expand.setChecked(True)
    QApplication.processEvents()
    assert card.expand.text() == "▾"
    assert card.details.isVisibleTo(card)
    editors = card.editors()
    assert {"black", "brightness", "white", "direction", "angle", "key"} <= set(editors)
    assert isinstance(editors["direction"].combo, QComboBox)
    assert isinstance(editors["key"].combo, QComboBox)
    assert editors["direction"].combo.currentText() == "angle"
    assert editors["angle"].slider is not None


def test_the_angle_direction_puts_the_angle_on_the_compact_card(rows: EffectRows) -> None:
    """The key settings follow the direction: white for rows, the angle for angle."""
    rows.load(_three_effects())
    QApplication.processEvents()
    card = rows.cards[1]
    assert card.compact_specs() == ("brightness", "angle")
    assert card.angle_row is not None

    stack = EffectStack()
    stack.add("pixel_sort", {"direction": "rows"})
    rows.load(stack)
    QApplication.processEvents()
    rows_again = rows.cards[0]
    assert rows_again.compact_specs() == ("brightness", "white")
    assert rows_again.angle_row is None
    assert [spec.id for spec in key_params("pixel_sort", {"direction": "rows"})] == [
        "brightness", "white"
    ]


def test_the_quick_angle_buttons_emit_a_free_angle(rows: EffectRows) -> None:
    """The five presets sit under the angle slider and each one sets that bearing."""
    params: list[tuple[int, dict]] = []
    rows.params_changed.connect(lambda i, p: params.append((i, p)))
    rows.load(_three_effects())
    QApplication.processEvents()
    card = rows.cards[1]
    assert card.angle_row is not None
    buttons = card.angle_row.findChildren(QToolButton)
    assert [button.text() for button in buttons] == ["0°", "45°", "90°", "180°", "270°"]
    assert tuple(float(button.text().rstrip("°")) for button in buttons) == QUICK_ANGLES

    button_45 = next(button for button in buttons if button.text() == "45°")
    button_45.click()
    QApplication.processEvents()
    assert params == [(1, {"angle": 45.0})]


def test_the_mask_selector_emits_mask_changed(rows: EffectRows) -> None:
    """The card offers the document's masks and announces the picked one, None included."""
    masks: list[tuple[int, object]] = []
    rows.mask_changed.connect(lambda i, mask: masks.append((i, mask)))
    rows.load(_three_effects(), mask_ids=["big", "small"])
    QApplication.processEvents()
    card = rows.cards[0]
    assert card.mask_box.objectName() == "effect_card_mask"
    assert [card.mask_box.itemText(i) for i in range(card.mask_box.count())] == [
        NO_MASK, "big", "small"
    ]

    card.mask_box.setCurrentIndex(card.mask_box.findData("small"))
    QApplication.processEvents()
    card.mask_box.setCurrentIndex(0)
    QApplication.processEvents()
    assert masks == [(0, "small"), (0, None)]

    # A later load shows the mask the slot actually wears, without announcing it.
    stack = _three_effects()
    stack.set_mask(1, "big")
    rows.load(stack)
    QApplication.processEvents()
    assert rows.cards[1].mask_box.currentData() == "big"


def test_a_value_update_keeps_the_card_and_its_expanded_state(rows: EffectRows) -> None:
    """Changing a value rewrites the editors in place: no rebuild, no fold, no focus loss."""
    stack = _three_effects()
    rows.load(stack)
    QApplication.processEvents()
    card = rows.cards[1]
    card.set_expanded(True)
    QApplication.processEvents()

    stack.set_params(1, {"direction": "angle", "angle": 120.0})
    stack.set_enabled(0, False)
    rows.load(stack)
    QApplication.processEvents()
    assert rows.cards[1] is card
    assert card.is_expanded()
    assert card.details.isVisibleTo(card)
    angle = card.editors()["angle"]
    assert angle.slider is not None
    # Degree-valued floats map 1:1 to real degrees on the slider, never squashed into 0..100.
    assert angle.slider.value() == 120
    assert float(angle.value()) == 120.0
    assert not rows.cards[0].switch.isChecked()


def test_the_expanded_state_is_remembered_per_slot_across_a_rebuild(rows: EffectRows) -> None:
    """A structural change rebuilds the cards but keeps slot 1 open."""
    rows.load(_three_effects())
    QApplication.processEvents()
    rows.cards[1].set_expanded(True)
    QApplication.processEvents()

    stack = _three_effects()
    stack.add("noise", {"amount": 0.1})
    rows.load(stack)
    QApplication.processEvents()
    assert len(rows.cards) == 4
    assert rows.cards[1].is_expanded()
    assert not rows.cards[0].is_expanded()
    assert not rows.cards[3].is_expanded()


def test_the_ntsc_presets_apply_inside_the_card(rows: EffectRows) -> None:
    """The six named NTSC presets live in the expanded card and apply in one pick."""
    params: list[tuple[int, dict]] = []
    rows.params_changed.connect(lambda i, p: params.append((i, p)))
    stack = EffectStack()
    stack.add("ntsc", {"snow": 0.0})
    rows.load(stack)
    QApplication.processEvents()
    card = rows.cards[0]
    card.set_expanded(True)
    QApplication.processEvents()
    assert card.ntsc_presets is not None
    names = [card.ntsc_presets.itemData(index) for index in range(card.ntsc_presets.count())]
    assert "Glitch Tape" in names
    assert names[0] == ""

    card.ntsc_presets.setCurrentIndex(names.index("Glitch Tape"))
    QApplication.processEvents()
    assert params[-1][0] == 0
    assert params[-1][1]["tracking_noise"] == 0.9
    assert card.ntsc_presets.currentIndex() == 0


# --- 4. the free-angle fix ---------------------------------------------------------


def test_free_angles_cover_the_circle_without_the_neutral_zero() -> None:
    """The pool of bearings is a 5 degree grid in [0, 360) that never draws 0."""
    assert FREE_ANGLES[0] == 5.0
    assert FREE_ANGLES[-1] == 355.0
    assert len(FREE_ANGLES) == 71
    assert 0.0 not in FREE_ANGLES
    assert all(0.0 < angle < 360.0 for angle in FREE_ANGLES)


def test_a_randomized_angle_sort_never_sits_at_zero() -> None:
    """randomize draws a real bearing whenever it picks the angle direction."""
    seen: list[float] = []
    for seed in range(80):
        params = _randomize_effect_params("pixel_sort", np.random.default_rng(seed))
        if params["direction"] != "angle":
            continue
        assert params["angle"] in FREE_ANGLES
        seen.append(params["angle"])
    assert seen, "no seed picked the angle direction at all"


def test_a_mutated_angle_sort_leaves_zero_behind() -> None:
    """A stuck 0 degrees is replaced by a real bearing; a real one is only perturbed."""
    drawn: set[float] = set()
    for seed in range(60):
        mutated = _mutate_effect_params(
            "pixel_sort", {"direction": "angle", "angle": 0.0}, np.random.default_rng(seed)
        )
        if mutated["direction"] == "angle":
            assert mutated["angle"] > 0.0, seed
            drawn.add(float(mutated["angle"]))
    assert drawn
    kept = _mutate_effect_params(
        "pixel_sort", {"direction": "angle", "angle": 90.0}, np.random.default_rng(3)
    )
    assert 0.0 < float(kept["angle"]) <= 180.0


def test_randomize_glitch_gives_every_angle_sort_a_bearing() -> None:
    """No pixel_sort of a randomized stack renders the neutral rows look by accident."""
    spec = PipelineSpec(algorithm_id=None, palette=None, post_effects=[], seed=4)
    found = 0
    for seed in range(120):
        generated = randomize_glitch(spec, seed)
        for instance in generated.post_effects:
            if instance.effect_id != "pixel_sort":
                continue
            angle = float(instance.params["angle"])
            assert 0.0 <= angle < 360.0
            if instance.params["direction"] == "angle":
                assert angle > 0.0
                found += 1
    assert found


def test_the_card_only_edits_parameters_the_effect_declares(rows: EffectRows) -> None:
    """The editors come from the registry, so a card can never invent a parameter."""
    declared = {spec.id for spec in get_effect("pixel_sort").params}
    assert {spec.id for spec in key_params("pixel_sort", {"direction": "angle"})} == {
        "brightness", "angle"
    }
    rows.load(_three_effects())
    QApplication.processEvents()
    card = rows.cards[1]
    card.set_expanded(True)
    QApplication.processEvents()
    assert set(card.editors()) == declared


# --- 5. Final polish: bilingual search, keyboard rows, identity-tracked expansion ----


def test_search_matches_french_and_english_accent_friendly(picker: EffectPickerPopover) -> None:
    """"flou" finds the Gaussian blur and "trainees"/"traînées" find Pixel sort."""
    from lattice.i18n import set_language

    try:
        set_language("fr")
        picker.search.setText("flou")
        QApplication.processEvents()
        assert "gaussian_blur" in [entry.id for entry in picker.visible_entries()]

        picker.search.setText("trainees")
        QApplication.processEvents()
        assert "pixel_sort" in [entry.id for entry in picker.visible_entries()]

        picker.search.setText("traînées")
        QApplication.processEvents()
        assert [entry.id for entry in picker.visible_entries()] == ["pixel_sort"]

        set_language("en")
        # The English source strings still match, and the French ones too.
        picker.search.setText("blur")
        QApplication.processEvents()
        assert "gaussian_blur" in [entry.id for entry in picker.visible_entries()]
        picker.search.setText("flou")
        QApplication.processEvents()
        assert "gaussian_blur" in [entry.id for entry in picker.visible_entries()]
    finally:
        set_language("en")
        picker.search.clear()
        QApplication.processEvents()


def test_rows_are_keyboard_focusable_and_enter_or_space_chooses(
    picker: EffectPickerPopover,
) -> None:
    """A row takes focus and answers Enter and Space like a button."""
    row = picker.row_for("noise")
    assert row is not None
    assert row.focusPolicy() == Qt.FocusPolicy.StrongFocus
    chosen: list[str] = []
    picker.effect_chosen.connect(chosen.append)
    for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
        event = QKeyEvent(QKeyEvent.Type.KeyPress, key, Qt.KeyboardModifier.NoModifier)
        row.keyPressEvent(event)
        QApplication.processEvents()
    assert chosen == ["noise", "noise", "noise"]


def test_expanded_state_follows_the_instance_when_moving(rows: EffectRows) -> None:
    """Moving the expanded card reorders the cards: the same instance stays expanded."""
    stack = _three_effects()
    rows.load(stack)
    QApplication.processEvents()
    rows.cards[1].set_expanded(True)  # pixel_sort
    QApplication.processEvents()

    stack.move(1, 0)
    rows.load(stack)
    QApplication.processEvents()
    assert rows.cards[0].is_expanded()
    assert not rows.cards[1].is_expanded()
    assert not rows.cards[2].is_expanded()


def test_expanded_state_follows_the_instance_when_removing(rows: EffectRows) -> None:
    """Removing a card never expands a different one; removing the expanded one folds all."""
    stack = _three_effects()
    rows.load(stack)
    QApplication.processEvents()
    rows.cards[1].set_expanded(True)  # pixel_sort
    QApplication.processEvents()

    stack.remove(0)  # noise goes; pixel_sort moves to index 0 and stays expanded
    rows.load(stack)
    QApplication.processEvents()
    assert rows.cards[0].is_expanded()
    assert not rows.cards[1].is_expanded()

    stack.remove(0)  # the expanded pixel_sort itself goes
    rows.load(stack)
    QApplication.processEvents()
    assert not any(card.is_expanded() for card in rows.cards)


def test_card_buttons_carry_accessible_names(rows: EffectRows) -> None:
    """The ▲ ▼ ▸ × header buttons announce what they do to screen readers."""
    rows.load(_three_effects())
    QApplication.processEvents()
    card = rows.cards[0]
    for button in (card.up, card.down, card.expand, card.remove):
        assert button.accessibleName().strip(), button.objectName()
    assert card.up.accessibleName() == "Move up"
    assert card.down.accessibleName() == "Move down"
    assert card.expand.accessibleName() == "Show all settings"
    assert card.remove.accessibleName() == "Remove"


# --- 6. Review fixes: drag cancelled by a rebuild, identity-tracked expansion -------


def test_a_rebuild_during_a_drag_cancels_the_drag_and_escape_stays_safe(
    rows: EffectRows,
) -> None:
    """A structural change mid-drag cancels it: no grab, no filter, no line, no move."""
    moves = _loaded_rows(rows)
    card = rows.cards[0]
    _start_drag_from_grip(card)
    assert card._drag_active
    assert rows._drag_card is card

    stack = _three_effects()
    stack.add("noise", {"amount": 0.3})
    rows.load(stack)  # the signature changed: _rebuild runs in the middle of the drag
    QApplication.processEvents()

    assert not card._drag_active
    assert card.property("dragging") is False
    assert rows._drag_card is None
    assert not rows._indicator.isVisible()

    # Escape afterwards reaches no drag and crashes nothing.
    escape = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
    assert rows.eventFilter(rows, escape) is False
    card.keyPressEvent(escape)
    QApplication.processEvents()
    assert moves == []


def test_cancel_drag_tolerates_a_card_already_in_destruction(rows: EffectRows) -> None:
    """cancel_drag on a deleted card must not raise: the filter and the line still go."""
    _loaded_rows(rows)
    card = rows.cards[0]
    card._drag_active = True
    rows._drag_card = card
    card.deleteLater()
    QApplication.processEvents()  # the C++ object is gone now

    rows.cancel_drag()  # must not raise RuntimeError
    assert rows._drag_card is None
    assert not rows._indicator.isVisible()


def test_editing_a_param_then_moving_keeps_the_card_expanded(rows: EffectRows) -> None:
    """Edit a parameter, then move the expanded card: the same card stays expanded."""
    stack = _three_effects()
    rows.load(stack)
    QApplication.processEvents()
    rows.cards[1].set_expanded(True)
    QApplication.processEvents()

    stack.set_params(1, {"direction": "angle", "angle": 120.0})
    rows.load(stack)  # value update: no rebuild
    QApplication.processEvents()
    assert rows.cards[1].is_expanded()

    stack.move(1, 0)  # reorder: the signature changes and the cards are rebuilt
    rows.load(stack)
    QApplication.processEvents()
    assert len(rows.cards) == 3
    assert rows.cards[0].is_expanded(), "the moved card lost its expanded state"
    assert not rows.cards[1].is_expanded()
    assert not rows.cards[2].is_expanded()


def test_two_identical_effects_have_independent_expanded_states(rows: EffectRows) -> None:
    """Two equal instances are two objects: expanding one never expands the other."""
    stack = EffectStack()
    stack.add("noise", {"amount": 0.2})
    stack.add("noise", {"amount": 0.2})
    rows.load(stack)
    QApplication.processEvents()
    rows.cards[0].set_expanded(True)
    QApplication.processEvents()

    stack.add("scanlines", {})
    rows.load(stack)  # rebuild with three cards, two of them identical noise
    QApplication.processEvents()
    assert len(rows.cards) == 3
    assert rows.cards[0].is_expanded()
    assert not rows.cards[1].is_expanded(), "the identical twin got expanded too"
    assert not rows.cards[2].is_expanded()

    rows.cards[1].set_expanded(True)
    QApplication.processEvents()
    assert rows.cards[0].is_expanded() and rows.cards[1].is_expanded()
    rows.cards[1].set_expanded(False)
    QApplication.processEvents()
    assert rows.cards[0].is_expanded()
    assert not rows.cards[1].is_expanded()
