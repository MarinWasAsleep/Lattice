"""Tests for the HSV colour wheel, its brightness bar and the editable swatch strip."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel, QToolButton, QWidget  # noqa: E402

from lattice.ui.color_wheel import (  # noqa: E402
    ColorWheel,
    ColorWheelPopover,
    ValueSlider,
    normalize_hex,
)
from lattice.ui.inspector import (  # noqa: E402
    MAX_SWATCHES,
    StepCombo,
    SwatchChip,
    SwatchStrip,
)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    """Return the shared offscreen QApplication."""
    app = QApplication.instance()
    return app if isinstance(app, QApplication) else QApplication([])


@pytest.fixture
def anchor(qapp: QApplication) -> QWidget:
    """A small real widget used as the popover anchor."""
    widget = QWidget()
    widget.resize(120, 24)
    widget.show()
    QApplication.processEvents()
    yield widget
    widget.close()
    widget.deleteLater()


# --------------------------------------------------------------------------- ColorWheel


def test_color_wheel_set_and_read_hs(qapp: QApplication) -> None:
    """set_hs stores the hue and clamps saturation, without emitting."""
    wheel = ColorWheel()
    wheel.resize(168, 168)
    seen: list[tuple[float, float]] = []
    wheel.hs_changed.connect(lambda hue, sat: seen.append((hue, sat)))
    wheel.set_hs(200.0, 0.25)
    assert wheel.hue() == pytest.approx(200.0)
    assert wheel.saturation() == pytest.approx(0.25)
    assert seen == []


def test_color_wheel_click_center_gives_zero_saturation(qapp: QApplication) -> None:
    """Clicking the middle selects a desaturated colour and emits the change."""
    wheel = ColorWheel()
    wheel.resize(168, 168)
    wheel.set_hs(210.0, 0.9)
    seen: list[tuple[float, float]] = []
    wheel.hs_changed.connect(lambda hue, sat: seen.append((hue, sat)))
    QTest.mouseClick(wheel, Qt.MouseButton.LeftButton, pos=QPoint(84, 84))
    assert seen
    assert seen[-1][1] <= 0.02
    assert wheel.saturation() <= 0.02


def test_color_wheel_click_edge_gives_full_saturation(qapp: QApplication) -> None:
    """Clicking near the right edge selects hue 0 at a saturation close to one."""
    wheel = ColorWheel()
    wheel.resize(168, 168)
    seen: list[tuple[float, float]] = []
    wheel.hs_changed.connect(lambda hue, sat: seen.append((hue, sat)))
    QTest.mouseClick(wheel, Qt.MouseButton.LeftButton, pos=QPoint(160, 84))
    assert seen
    hue, saturation = seen[-1]
    assert hue == pytest.approx(0.0, abs=4.0)
    assert saturation > 0.9


def test_color_wheel_drag_emits_in_real_time(qapp: QApplication) -> None:
    """A press followed by a move keeps emitting while the pointer travels."""
    wheel = ColorWheel()
    wheel.resize(168, 168)
    wheel.set_hs(0.0, 0.0)
    seen: list[tuple[float, float]] = []
    wheel.hs_changed.connect(lambda hue, sat: seen.append((hue, sat)))
    QTest.mousePress(wheel, Qt.MouseButton.LeftButton, pos=QPoint(84, 84))
    QTest.mouseMove(wheel, QPoint(120, 84))
    QTest.mouseMove(wheel, QPoint(160, 84))
    QTest.mouseRelease(wheel, Qt.MouseButton.LeftButton, pos=QPoint(160, 84))
    assert len(seen) >= 2
    assert seen[-1][1] > 0.9


def test_color_wheel_paints_without_crashing(qapp: QApplication) -> None:
    """The cached wheel image renders offscreen and rebuilds on resize."""
    wheel = ColorWheel()
    wheel.resize(120, 120)
    wheel.show()
    QApplication.processEvents()
    wheel.resize(168, 168)
    QApplication.processEvents()
    assert wheel.grab().isNull() is False
    wheel.close()


# -------------------------------------------------------------------------- ValueSlider


def test_value_slider_click_left_is_black_and_emits(qapp: QApplication) -> None:
    """Clicking the far left sets the value to zero and emits it."""
    slider = ValueSlider()
    slider.resize(168, 18)
    slider.set_value(1.0)
    seen: list[float] = []
    slider.value_changed.connect(seen.append)
    QTest.mouseClick(slider, Qt.MouseButton.LeftButton, pos=QPoint(2, 9))
    assert seen
    assert 0.0 <= seen[-1] <= 0.05
    assert slider.value() <= 0.05


def test_value_slider_click_right_is_white_and_emits(qapp: QApplication) -> None:
    """Clicking the far right sets the value to one and emits it."""
    slider = ValueSlider()
    slider.resize(168, 18)
    slider.set_value(0.0)
    seen: list[float] = []
    slider.value_changed.connect(seen.append)
    QTest.mouseClick(slider, Qt.MouseButton.LeftButton, pos=QPoint(166, 9))
    assert seen
    assert 0.95 <= seen[-1] <= 1.0
    assert slider.value() >= 0.95


def test_value_slider_drag_stays_in_unit_interval(qapp: QApplication) -> None:
    """Dragging beyond the widget bounds clamps the emitted value."""
    slider = ValueSlider()
    slider.resize(168, 18)
    seen: list[float] = []
    slider.value_changed.connect(seen.append)
    QTest.mousePress(slider, Qt.MouseButton.LeftButton, pos=QPoint(80, 9))
    QTest.mouseMove(slider, QPoint(-40, 9))
    QTest.mouseRelease(slider, Qt.MouseButton.LeftButton, pos=QPoint(-40, 9))
    assert seen
    assert all(0.0 <= value <= 1.0 for value in seen)
    assert seen[-1] == pytest.approx(0.0)


# --------------------------------------------------------------------- ColorWheelPopover


def test_popover_open_for_loads_initial_hex(anchor: QWidget) -> None:
    """open_for shows the popover and loads the requested colour silently."""
    popover = ColorWheelPopover()
    seen: list[str] = []
    popover.color_changed.connect(seen.append)
    popover.open_for(anchor, "#FF0000")
    assert popover.isVisible()
    assert popover.current_color() == "#FF0000"
    assert popover._hex_edit.text() == "#FF0000"
    assert popover._wheel.saturation() == pytest.approx(1.0)
    assert seen == []
    popover.close()


def test_popover_drag_emits_live_hex(anchor: QWidget) -> None:
    """Dragging the wheel emits an uppercase #RRGGBB colour during the gesture."""
    popover = ColorWheelPopover()
    popover.open_for(anchor, "#FF0000")
    seen: list[str] = []
    popover.color_changed.connect(seen.append)
    wheel = popover._wheel
    QTest.mousePress(wheel, Qt.MouseButton.LeftButton, pos=QPoint(84, 84))
    QTest.mouseMove(wheel, QPoint(120, 40))
    QTest.mouseRelease(wheel, Qt.MouseButton.LeftButton, pos=QPoint(120, 40))
    assert seen
    assert normalize_hex(seen[-1]) == seen[-1]
    assert seen[-1] != "#FF0000"
    assert popover.current_color() == seen[-1]
    assert popover._hex_edit.text() == seen[-1]
    popover.close()


def test_popover_typing_valid_hex_updates_wheel_and_emits(anchor: QWidget) -> None:
    """A valid six-digit hex typed in the field moves the wheel and emits the colour."""
    popover = ColorWheelPopover()
    popover.open_for(anchor, "#FF0000")
    seen: list[str] = []
    popover.color_changed.connect(seen.append)
    popover._hex_edit.setText("#00FF00")
    assert seen == ["#00FF00"]
    assert popover._wheel.hue() == pytest.approx(120.0, abs=2.0)
    assert popover._wheel.saturation() == pytest.approx(1.0)
    assert popover._value.value() == pytest.approx(1.0)
    popover.close()


def test_popover_invalid_hex_does_not_emit(anchor: QWidget) -> None:
    """An incomplete or non-hex string leaves the colour and the signals alone."""
    popover = ColorWheelPopover()
    popover.open_for(anchor, "#FF0000")
    seen: list[str] = []
    popover.color_changed.connect(seen.append)
    popover._hex_edit.setText("#12345")
    popover._hex_edit.setText("#GGGGGG")
    popover._hex_edit.setText("nope")
    assert seen == []
    assert popover.current_color() == "#FF0000"
    popover.close()


def test_popover_invert_flips_to_the_complement(anchor: QWidget) -> None:
    """Invert rotates the hue by 180 degrees and emits the complementary colour."""
    popover = ColorWheelPopover()
    popover.open_for(anchor, "#FF0000")
    seen: list[str] = []
    popover.color_changed.connect(seen.append)
    popover._invert_button.click()
    assert seen == ["#00FFFF"]
    assert popover.current_color() == "#00FFFF"
    assert popover._hex_edit.text() == "#00FFFF"
    popover.close()


def test_popover_transparent_option_toggles_with_the_flag(anchor: QWidget) -> None:
    """Transparent is offered only when allowed, and clicking it emits ``transparent``."""
    popover = ColorWheelPopover()
    popover.open_for(anchor, "#FF0000", allow_transparent=False)
    assert popover._transparent_button.isVisible() is False
    popover.close()

    popover = ColorWheelPopover()
    popover.open_for(anchor, "#FF0000", allow_transparent=True)
    assert popover._transparent_button.isVisible() is True
    seen: list[str] = []
    popover.color_changed.connect(seen.append)
    popover._transparent_button.click()
    assert seen == ["transparent"]
    assert popover.current_color() == "transparent"
    assert popover._hex_edit.text() == "transparent"
    popover.close()


def test_popover_drag_release_commits(anchor: QWidget) -> None:
    """Releasing the wheel emits color_committed with the live colour."""
    popover = ColorWheelPopover()
    popover.open_for(anchor, "#FF0000")
    committed: list[str] = []
    popover.color_committed.connect(committed.append)
    wheel = popover._wheel
    QTest.mousePress(wheel, Qt.MouseButton.LeftButton, pos=QPoint(84, 84))
    QTest.mouseMove(wheel, QPoint(150, 84))
    QTest.mouseRelease(wheel, Qt.MouseButton.LeftButton, pos=QPoint(150, 84))
    assert committed
    assert committed[-1] == popover.current_color()
    popover.close()


def test_popover_close_commits_the_current_colour(anchor: QWidget) -> None:
    """Closing the popup, the way a click outside does, commits the colour once."""
    popover = ColorWheelPopover()
    popover.open_for(anchor, "#123456")
    committed: list[str] = []
    popover.color_committed.connect(committed.append)
    popover.close()
    assert committed == ["#123456"]


def test_popover_eyedropper_without_a_hook_returns_false(anchor: QWidget) -> None:
    """With no hook registered, apply_eyedropper refuses cleanly instead of raising."""
    popover = ColorWheelPopover()
    popover.open_for(anchor, "#FF0000")
    assert popover.apply_eyedropper() is False
    assert popover.current_color() == "#FF0000"
    popover.close()


def test_popover_eyedropper_hook_supplies_the_colour(anchor: QWidget) -> None:
    """A registered hook feeds its colour into the popover and emits it."""
    popover = ColorWheelPopover()
    popover.set_eyedropper(lambda: "#00FF00")
    popover.open_for(anchor, "#FF0000")
    seen: list[str] = []
    popover.color_changed.connect(seen.append)
    assert popover.apply_eyedropper() is True
    assert seen == ["#00FF00"]
    assert popover.current_color() == "#00FF00"
    popover.close()


def test_popover_click_on_black_lifts_the_value(anchor: QWidget) -> None:
    """Clicking the wheel on a black swatch lifts brightness: the colour is not black."""
    popover = ColorWheelPopover()
    popover.open_for(anchor, "#000000")
    assert popover._value.value() <= 0.01
    seen: list[str] = []
    popover.color_changed.connect(seen.append)
    wheel = popover._wheel
    QTest.mouseClick(wheel, Qt.MouseButton.LeftButton, pos=QPoint(160, 84))
    QApplication.processEvents()
    assert popover._value.value() > 0.99
    assert seen
    assert seen[-1] != "#000000"
    assert normalize_hex(seen[-1]) == seen[-1]
    assert popover.current_color() == seen[-1]
    popover.close()


def test_popover_wheel_keeps_hue_and_sat_when_value_was_dragged_to_black(
    anchor: QWidget,
) -> None:
    """Sliding brightness to 0 then clicking the wheel never loses hue/saturation."""
    popover = ColorWheelPopover()
    popover.open_for(anchor, "#FF0000")
    slider = popover._value
    QTest.mouseClick(slider, Qt.MouseButton.LeftButton, pos=QPoint(2, 9))
    assert popover.current_color() == "#000000"
    # The internal HSV is still red at full saturation: only the value hit zero.
    assert popover._wheel.hue() == pytest.approx(0.0, abs=2.0)
    assert popover._wheel.saturation() == pytest.approx(1.0)
    seen: list[str] = []
    popover.color_changed.connect(seen.append)
    QTest.mouseClick(popover._wheel, Qt.MouseButton.LeftButton, pos=QPoint(160, 84))
    assert seen[-1] != "#000000"
    assert seen[-1].startswith("#FF")  # hue 0, saturation ~1, value lifted back to 1
    popover.close()


def test_popover_invert_on_black_gives_white(anchor: QWidget) -> None:
    """Inverting #000000 channel-wise (255 - channel) produces #FFFFFF."""
    popover = ColorWheelPopover()
    popover.open_for(anchor, "#000000")
    seen: list[str] = []
    popover.color_changed.connect(seen.append)
    popover._invert_button.click()
    assert seen == ["#FFFFFF"]
    assert popover.current_color() == "#FFFFFF"
    assert popover._hex_edit.text() == "#FFFFFF"
    popover.close()


def test_popover_labels_are_translated(anchor: QWidget) -> None:
    """Every button of the popover goes through tr()."""
    from lattice.i18n import tr

    popover = ColorWheelPopover()
    popover.open_for(anchor, "#FF0000", allow_transparent=True)
    assert popover._transparent_button.text() == tr("Transparent")
    assert popover._invert_button.text() == tr("Invert")
    assert popover._done_button.text() == tr("Done")
    popover.close()


# ------------------------------------------------------------------------- SwatchStrip


def test_swatch_strip_stays_backward_compatible(qapp: QApplication) -> None:
    """The default strip is a read-only row with the old colors/set_colors contract."""
    strip = SwatchStrip()
    strip.set_colors(["#FF0000", "#00FF00", "#0000FF"])
    assert strip.colors() == ["#FF0000", "#00FF00", "#0000FF"]
    chips = strip.findChildren(QLabel, "swatch_chip")
    assert len(chips) == 3
    assert strip.findChild(QToolButton, "swatch_add") is None
    assert strip.is_editable() is False


def test_swatch_strip_truncates_display_but_keeps_every_colour(qapp: QApplication) -> None:
    """More than MAX_SWATCHES colours show the first ones plus a ``+n`` counter."""
    colors = [f"#{index:02X}0000" for index in range(MAX_SWATCHES + 4)]
    strip = SwatchStrip()
    strip.set_colors(colors)
    assert strip.colors() == colors
    assert len(strip.findChildren(QLabel, "swatch_chip")) == MAX_SWATCHES
    assert strip.findChild(QLabel, "swatch_more") is not None


def test_swatch_strip_editable_renders_chips_and_add_button(qapp: QApplication) -> None:
    """Editable mode turns each colour into a SwatchChip and appends the '+' button."""
    strip = SwatchStrip()
    strip.set_editable(True)
    strip.set_colors(["#FF0000", "#00FF00"])
    chips = strip.findChildren(SwatchChip, "swatch_chip")
    assert len(chips) == 2
    assert [chip.color() for chip in chips] == ["#FF0000", "#00FF00"]
    add = strip.findChild(QToolButton, "swatch_add")
    assert add is not None
    assert add.text() == "+"


def test_swatch_strip_left_click_opens_popover_and_edits_live(qapp: QApplication) -> None:
    """Clicking a chip opens the wheel and drags update both the chip and color_edited."""
    strip = SwatchStrip()
    strip.resize(320, 200)
    strip.set_editable(True)
    strip.set_colors(["#FF0000", "#00FF00", "#0000FF"])
    strip.show()
    QApplication.processEvents()
    chip = strip.findChildren(SwatchChip, "swatch_chip")[0]
    QTest.mouseClick(chip, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    popover = strip.popover()
    assert popover is not None
    assert popover.isVisible()
    seen: list[tuple[int, str]] = []
    strip.color_edited.connect(lambda index, color: seen.append((index, color)))
    wheel = popover._wheel
    QTest.mousePress(wheel, Qt.MouseButton.LeftButton, pos=QPoint(84, 84))
    QTest.mouseMove(wheel, QPoint(120, 40))
    QTest.mouseRelease(wheel, Qt.MouseButton.LeftButton, pos=QPoint(120, 40))
    QApplication.processEvents()
    assert seen
    index, color = seen[-1]
    assert index == 0
    assert normalize_hex(color) == color
    assert color != "#FF0000"
    assert strip.colors()[0] == color
    assert chip.color() == color
    popover.close()
    strip.close()


def test_swatch_strip_right_click_removes_above_two_colours(qapp: QApplication) -> None:
    """A right click removes one chip, but never drops the palette below two colours."""
    strip = SwatchStrip()
    strip.set_editable(True)
    strip.set_colors(["#FF0000", "#00FF00", "#0000FF", "#FFFFFF"])
    seen: list[int] = []
    strip.color_removed.connect(seen.append)
    chip = strip.findChildren(SwatchChip, "swatch_chip")[1]
    QTest.mouseClick(chip, Qt.MouseButton.RightButton)
    assert seen == [1]
    assert strip.colors() == ["#FF0000", "#0000FF", "#FFFFFF"]

    seen.clear()
    strip.set_colors(["#FF0000", "#00FF00"])
    chip = strip.findChildren(SwatchChip, "swatch_chip")[0]
    QTest.mouseClick(chip, Qt.MouseButton.RightButton)
    assert seen == []
    assert strip.colors() == ["#FF0000", "#00FF00"]


def test_swatch_strip_add_button_emits_a_contrasting_colour(qapp: QApplication) -> None:
    """The '+' button appends a colour that is absent from the strip and emits it."""
    strip = SwatchStrip()
    strip.set_editable(True)
    strip.set_colors(["#FF0000", "#00FF00"])
    seen: list[str] = []
    strip.color_added.connect(seen.append)
    add = strip.findChild(QToolButton, "swatch_add")
    assert add is not None
    QTest.mouseClick(add, Qt.MouseButton.LeftButton)
    assert len(seen) == 1
    assert normalize_hex(seen[0]) == seen[0]
    assert seen[0] not in {"#FF0000", "#00FF00"}
    assert strip.colors()[-1] == seen[0]
    assert len(strip.colors()) == 3


def test_swatch_strip_wraps_sixteen_colours_over_two_rows(qapp: QApplication) -> None:
    """A 16-colour palette uses two rows inside the inspector width."""
    colors = [f"#{index:02X}{index:02X}00" for index in range(MAX_SWATCHES)]
    strip = SwatchStrip()
    strip.set_editable(True)
    strip.set_colors(colors)
    strip.resize(320, 200)
    strip.show()
    QApplication.processEvents()
    chips = strip.findChildren(SwatchChip, "swatch_chip")
    assert len(chips) == MAX_SWATCHES
    assert chips[0].x() < chips[1].x()
    assert chips[10].y() > chips[0].y()
    assert max(chip.x() + chip.width() for chip in chips) <= 320
    strip.close()


def test_swatch_strip_shrinking_palette_leaves_exactly_the_new_chips(qapp: QApplication) -> None:
    """16 colours -> 4 colours leaves exactly 4 visible chips, no lingering old ones."""
    strip = SwatchStrip()
    strip.set_editable(True)
    strip.set_colors([f"#{index:02X}{index:02X}00" for index in range(MAX_SWATCHES)])
    strip.resize(320, 200)
    strip.show()
    QApplication.processEvents()
    assert len(strip.findChildren(SwatchChip, "swatch_chip")) == MAX_SWATCHES

    strip.set_colors(["#FF0000", "#00FF00", "#0000FF", "#FFFFFF"])
    strip.show()
    QApplication.processEvents()
    chips = strip.findChildren(SwatchChip, "swatch_chip")
    assert len(chips) == 4
    assert [chip.color() for chip in chips] == ["#FF0000", "#00FF00", "#0000FF", "#FFFFFF"]
    assert all(chip.isVisibleTo(strip) for chip in chips)
    strip.close()


def test_swatch_strip_opening_the_popover_five_times_leaves_at_most_one(
    qapp: QApplication,
) -> None:
    """Each new popover closes the previous one (WA_DeleteOnClose): no leak."""
    strip = SwatchStrip()
    strip.resize(320, 200)
    strip.set_editable(True)
    strip.set_colors(["#FF0000", "#00FF00", "#0000FF", "#FFFFFF"])
    strip.show()
    QApplication.processEvents()
    chip = strip.findChildren(SwatchChip, "swatch_chip")[0]
    for _ in range(5):
        QTest.mouseClick(chip, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
    popovers = strip.findChildren(ColorWheelPopover)
    assert len(popovers) <= 1
    current = strip.popover()
    if current is not None:
        assert current in popovers
        current.close()
        QApplication.processEvents()
    assert len(strip.findChildren(ColorWheelPopover)) == 0
    strip.close()


def test_swatch_chips_and_add_button_are_keyboard_accessible(qapp: QApplication) -> None:
    """Chips and the '+' button take focus and carry a tooltip and accessible name."""
    from PySide6.QtCore import Qt as _Qt

    strip = SwatchStrip()
    strip.set_editable(True)
    strip.set_colors(["#FF0000", "#00FF00"])
    chip = strip.findChildren(SwatchChip, "swatch_chip")[0]
    add = strip.findChild(QToolButton, "swatch_add")
    assert chip.focusPolicy() == _Qt.FocusPolicy.StrongFocus
    assert add is not None and add.focusPolicy() == _Qt.FocusPolicy.StrongFocus
    assert chip.toolTip().strip()
    assert chip.accessibleName().strip()
    assert add.toolTip().strip()
    assert add.accessibleName().strip()


def test_step_combo_wraps_from_the_placeholder_to_the_last_entry(qapp: QApplication) -> None:
    """With currentIndex() == -1, stepping back lands on the last item, not count - 2."""
    combo = StepCombo()
    combo.set_items([(f"Item {index}", index) for index in range(4)])
    combo.select_data(None)  # placeholder state: currentIndex() == -1
    assert combo.combo.currentIndex() == -1
    seen: list[int] = []
    combo.activated.connect(seen.append)
    combo.step(-1)
    assert combo.combo.currentIndex() == 3
    assert seen == [3]
    combo.select_data(None)
    combo.step(1)
    assert combo.combo.currentIndex() == 0
    assert seen == [3, 0]
    # From a real entry the wrap-around still works both ways.
    combo.select_data(0)
    combo.step(-1)
    assert combo.combo.currentIndex() == 3
    combo.step(1)
    assert combo.combo.currentIndex() == 0
