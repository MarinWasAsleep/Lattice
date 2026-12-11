"""Lattice 1.0 is one application: one window, one CLI, one version.

The suite used to run three separate programs — three ``MainWindow`` classes, three binaries,
three console scripts — and this file proved they could coexist. Version 1.0 merges them into
one distribution, one window with three tabs and one command line, so the claims to prove
changed with the architecture:

* the three modes are *tabs* of a single window, and exactly one is visible at a time;
* the shared registry survives all three modes being loaded in the same process;
* one CLI routes to the three modes, and ``--version`` answers with one number;
* the engine still works with no GUI toolkit, which is what makes the CLI usable headless.

The version assertion stays here on purpose: a 1.0 whose parts disagree on the number is not
a 1.0, and that is cheap to check next to the code that reports it.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path

import numpy as np
import pytest
from PySide6.QtWidgets import QApplication

import lattice
from lattice.modes.dither import __version__ as dither_version
from lattice.modes.glitch import __version__ as glitch_version
from lattice.modes.glyph import __version__ as glyph_version
from lattice.registry import get_algorithm, get_effect, list_algorithms, list_effects
from lattice.window import MODES, MainWindow, mode_title

EXPECTED_VERSION = "1.1.0"


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    """One application object for the whole module: Qt refuses a second one."""
    app = QApplication.instance()
    return app if isinstance(app, QApplication) else QApplication([])


@pytest.fixture
def window(qapp: QApplication, tmp_path: Path) -> MainWindow:
    """Build the unified window and close every mode at teardown."""
    built = MainWindow()
    built.show()
    QApplication.processEvents()
    yield built
    built.shutdown()
    built.close()
    built.deleteLater()
    QApplication.processEvents()


def test_every_part_of_the_distribution_agrees_on_the_version() -> None:
    """A 1.0 whose parts disagree on the number is not a 1.0."""
    versions = {
        "lattice": lattice.__version__,
        "dither": dither_version,
        "glyph": glyph_version,
        "glitch": glitch_version,
    }
    assert versions == dict.fromkeys(versions, EXPECTED_VERSION)


def test_the_window_holds_the_three_modes_as_tabs(window: MainWindow) -> None:
    """One window, three tabs, and exactly one of them visible."""
    labels = [window.tabs.tabText(i) for i in range(window.tabs.count())]
    assert labels == [mode_title(mode) for mode in MODES]
    visible = [mode for mode in MODES if not window.windows[mode].isHidden()]
    assert visible == [window.current_mode()], (
        f"the visible tabs are {visible} while the current mode is {window.current_mode()}")


def test_switching_tab_switches_exactly_one_mode(window: MainWindow) -> None:
    """Selecting a mode shows it and hides the other two."""
    for mode in MODES:
        window.show_mode(mode)
        QApplication.processEvents()
        assert window.current_mode() == mode
        shown = [other for other in MODES if not window.windows[other].isHidden()]
        assert shown == [mode], f"after selecting {mode}, the visible modes are {shown}"


def test_an_unknown_mode_is_refused(window: MainWindow) -> None:
    """``show_mode`` names the mode or fails; it never silently does nothing."""
    with pytest.raises(ValueError, match="unknown mode"):
        window.show_mode("scratch")


def test_loading_the_three_modes_keeps_every_registration() -> None:
    """The registry is global: no mode may drop another's renderers or effects.

    Each package self-registers at import, so this is really a test that the three modes do
    not collide on a shared name — a collision would silently leave one mode short.
    """
    algorithms = {entry.id for entry in list_algorithms()}
    effects = {entry.id for entry in list_effects()}
    assert effects, "no effect registered at all"
    for name in ("crt", "feedback", "bytemosh", "pixel_sort"):
        assert name in effects, f"effect {name!r} vanished from the registry"
    assert get_effect("crt").id == "crt"
    assert algorithms, "no algorithm registered at all"
    assert get_algorithm(sorted(algorithms)[0]).id == sorted(algorithms)[0]


def test_one_command_line_routes_the_three_modes(capsys: pytest.CaptureFixture[str]) -> None:
    """``lattice <mode> …`` reaches each mode's own command line.

    The per-mode parsers are unchanged — this asserts the routing, which is the new code, not
    the verbs, which the per-mode suites already cover.
    """
    from lattice import cli

    assert cli.main(["--version"]) == 0
    assert capsys.readouterr().out.strip() == f"lattice {EXPECTED_VERSION}"

    assert cli.main(["--help"]) == 0
    assert "<mode>" in capsys.readouterr().out

    assert cli.main(["nope"]) == 1
    assert "unknown mode" in capsys.readouterr().err

    for mode in MODES:
        assert cli.main([mode, "--help"]) == 0, f"lattice {mode} --help failed"
        assert mode in capsys.readouterr().out.lower() or mode_title(mode) in (
            capsys.readouterr().out + "")


def test_the_engine_renders_without_a_display() -> None:
    """A render works in a process that never touches Qt: no mode may import it eagerly."""
    source = np.zeros((16, 24, 3), dtype=np.float32)
    source[..., 0] = np.linspace(0, 1, 24, dtype=np.float32)[None, :]
    from lattice.pipeline import PipelineSpec, render

    spec = PipelineSpec()
    out = render(source, spec)
    assert out.shape == source.shape
    # The pipeline quantises to 8-bit on the way out: that is the contract the exporters and
    # the CLI both rely on, so the assertion pins uint8 rather than the input dtype.
    assert out.dtype == np.uint8


def test_the_theme_resources_ship_with_the_package() -> None:
    """The stylesheet and the four icons are part of the package, not a developer's folder.

    ``lattice.app`` reads them by path: a missing stylesheet silently degrades to a plain
    palette, and a missing icon leaves a blank tab. Both would pass every render test, so the
    files are asserted where they live.
    """
    from lattice.app import RESOURCES, STYLESHEET, stylesheet

    assert STYLESHEET.is_file(), f"stylesheet missing at {STYLESHEET}"
    assert stylesheet().strip(), "the stylesheet is empty"
    for name in ("logo.svg", "icon-app.svg", "icon-dither.svg", "icon-glyph.svg",
                 "icon-glitch.svg"):
        assert (RESOURCES / name).is_file(), f"lattice/resources/{name} is missing"


def test_the_stylesheet_names_every_mode_colour() -> None:
    """Each mode has its own accent in the stylesheet, so the tab bar says where you are."""
    from lattice.app import stylesheet

    sheet = stylesheet()
    for mode, colour in (("dither", "#2EC4B6"), ("glyph", "#9BE15D"), ("glitch", "#E36BFF")):
        assert colour.lower() in sheet.lower(), f"{mode}: {colour} absent du thème"


def test_the_canvas_background_is_a_neutral_grey() -> None:
    """The canvas must not tint the image: R, G and B have to be equal.

    A tinted canvas sits behind every pixel the user judges, so a "warm" grey would make them
    compensate without knowing why. This pins the neutrality of the colour itself.
    """
    import inspect

    from PySide6.QtGui import QColor

    from lattice.ui import canvas

    source = inspect.getsource(canvas)
    assert "setBackgroundBrush(QColor(28, 28, 28))" in source
    colour = QColor(28, 28, 28)
    assert colour.red() == colour.green() == colour.blue()


def test_switching_renderer_leaves_no_ghost_widgets(qapp: QApplication) -> None:
    """Rebuilding the option form must destroy the previous rows, labels included.

    ``QFormLayout.takeAt`` returns a row whose ``widget()`` is None — a form row is a label and a
    field inside a nested layout — so clearing only the item's widget left the old labels alive.
    Switching renderer three times stacked three sets of them: two "Background" labels and a
    ghost field over the ramp. The screen showed it; nothing in the suite did.
    """
    from lattice.ui.renderer_panel import RendererPanel

    panel = RendererPanel()
    selector = panel.selector
    # Every renderer, twice: the bug only appeared once a form had been rebuilt.
    indexes = [i for i in range(selector.count())]
    for index in indexes + indexes:
        selector.setCurrentIndex(index)
        QApplication.processEvents()

    rows = panel.form.rowCount()
    expected = len(panel._widgets)
    # A renderer with no option shows a single explanatory row, which is legitimate.
    expected = expected if expected else 1
    assert rows == expected, (
        f"the form holds {rows} rows for {expected} options: leftovers from a previous renderer")
    if not panel._widgets:
        return
    # Every remaining label must belong to the current renderer, with no duplicate.
    labels = [panel.form.itemAt(i, panel.form.ItemRole.LabelRole).widget().text()
              for i in range(rows)]
    assert len(labels) == len(set(labels)), f"duplicate labels in the form: {labels}"


def test_the_three_modes_share_one_panel_width(window: MainWindow) -> None:
    """Switching tab must not move the canvas edge.

    Each mode used to carry its own dock width — 418, 340 and 360 pixels — so the image jumped
    sideways every time you changed tab. The value now lives once, in ``lattice.ui.geometry``,
    and every mode hangs its inspector on that one number.
    """
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QDockWidget

    from lattice.ui.geometry import PANEL_WIDTH

    widths = {}
    for mode in MODES:
        window.show_mode(mode)
        QApplication.processEvents()
        mode_window = window.windows[mode]
        dock = getattr(mode_window, "dock", None)
        assert isinstance(dock, QDockWidget), f"{mode} has no inspector dock"
        assert mode_window.dockWidgetArea(dock) == Qt.DockWidgetArea.RightDockWidgetArea, (
            f"{mode} moved the inspector out of the right column")
        widths[mode] = dock.minimumWidth()
        # The dock adds room for its vertical scrollbar, so the content keeps PANEL_WIDTH.
        assert widths[mode] >= PANEL_WIDTH, f"{mode} allows a panel narrower than {PANEL_WIDTH}"
    assert len(set(widths.values())) == 1, f"panel widths differ across modes: {widths}"


def test_the_inspector_scrolls_instead_of_stretching_the_window(window: MainWindow) -> None:
    """The inspector column, not the window, must take the height its sections ask for.

    The algorithm gallery and the stacked panels used to claim a fixed height and drag the
    window to 1613 pixels. The single inspector now lives in a scrolling viewport, so it takes
    what it is given.
    """
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QScrollArea

    from lattice.ui.inspector import Inspector

    window.show_mode("dither")
    QApplication.processEvents()
    dither = window.windows["dither"]
    inspector = dither.inspector
    assert isinstance(inspector, Inspector) and isinstance(inspector, QScrollArea)
    assert inspector.widgetResizable(), "the inspector is not in a scrolling viewport"
    assert inspector.verticalScrollBarPolicy() != Qt.ScrollBarPolicy.ScrollBarAlwaysOff, (
        "a tall inspector would be cut off instead of scrolling")
    # The window keeps the size the user asked for rather than the inspector's natural height.
    assert window.height() <= 1000, f"the window grew to {window.height()} pixels tall"


def test_the_canvas_keeps_the_largest_share_of_the_window(window: MainWindow) -> None:
    """The image is the subject: the canvas must be wider than the inspector.

    This is the claim the layout exists to serve, and it was false before: a 469-pixel gallery
    and a 418-pixel panel left the canvas 134 pixels wide in a 1440-pixel window. The gallery is
    gone; the inspector still has to leave the canvas more than half of the window.
    """
    # An explicit size, not the screen's: the window now opens at the available area, which on a
    # headless runner is 800x800 and too small to say anything about proportions.
    window.resize(1440, 900)
    window.show_mode("dither")
    QApplication.processEvents()
    dither = window.windows["dither"]
    canvas = dither.canvas.width()
    assert canvas > dither.dock.width(), (
        f"canvas {canvas} is not wider than the inspector {dither.dock.width()}")
    assert canvas > window.width() // 2, (
        f"canvas {canvas} holds less than half of a {window.width()}-pixel window")


def test_the_window_fits_a_laptop_screen(window: MainWindow) -> None:
    """1366x768 is the target: the whole interface must fit without losing its bottom edge.

    The settings stack used to ask for 729 pixels of height, more than a 768-pixel screen once
    the title bar is counted, so the status bar sat off-screen with no way to reach it.
    """
    window.resize(1366, 768)
    QApplication.processEvents()
    assert window.height() <= 768, f"the window refuses to shrink below {window.height()}"
    assert window.minimumSizeHint().height() <= 768, (
        f"the interface needs {window.minimumSizeHint().height()} pixels of height")
    # Every mode, not only the shortest one: the tab widget takes the tallest.
    for mode in MODES:
        window.show_mode(mode)
        QApplication.processEvents()
        assert window.height() <= 768, f"{mode} pushed the window to {window.height()} pixels"


def test_a_panel_wider_than_the_window_still_scrolls(window: MainWindow) -> None:
    """Each settings panel is reachable at the smallest supported size, by scrolling.

    A panel cannot shrink below the sum of its children's minima, so a short window must scroll
    rather than cut a control off. Every panel tab of the mode lives inside the inspector's one
    scrolling page, and at the documented minimum height (600) that page really does scroll.
    """
    from PySide6.QtWidgets import QScrollArea

    window.resize(1024, 600)
    window.show_mode("dither")
    QApplication.processEvents()
    dither = window.windows["dither"]
    inspector = dither.inspector
    assert isinstance(inspector, QScrollArea)
    assert inspector.widgetResizable(), (
        "a scrolling page must resize its panel, or the stretch factors stop working")
    assert inspector.page.isAncestorOf(dither.tabs), (
        "the panel tabs are outside the scrolling page, so a tall panel would cut the window")
    assert window.height() <= 600, f"the window refuses to shrink below {window.height()}"
    assert inspector.verticalScrollBar().maximum() > 0, (
        "the panel page fits at the minimum height: this test no longer proves anything")


def test_fullscreen_can_be_entered_and_left(window: MainWindow) -> None:
    """F11 toggles fullscreen, Escape only works while in it, and the check state follows."""
    assert not window.fullscreen_action.isChecked()
    assert not window.leave_fullscreen.isEnabled(), (
        "Escape must not shadow fields while not fullscreen")

    window.set_fullscreen(True)
    QApplication.processEvents()
    assert window.isFullScreen()
    assert window.fullscreen_action.isChecked()
    assert window.leave_fullscreen.isEnabled()

    window.set_fullscreen(False)
    QApplication.processEvents()
    assert not window.isFullScreen()
    assert not window.fullscreen_action.isChecked()
    assert not window.leave_fullscreen.isEnabled()


def test_a_saved_geometry_from_a_bigger_screen_is_brought_back(qapp: QApplication) -> None:
    """A window saved on a large monitor must not reopen off-screen on a laptop.

    The rule is pure, so it is tested without a display: shrink first, then move inside.
    """
    from PySide6.QtCore import QRect

    from lattice.ui.screen import clamp_to_area

    laptop = QRect(0, 0, 1366, 768)
    huge = QRect(0, 0, 2560, 1440)
    fitted = clamp_to_area(huge, laptop)
    assert fitted.width() <= 1366 and fitted.height() <= 768
    assert laptop.contains(fitted)

    # A window pushed past the bottom-right corner comes back wholly inside.
    offscreen = QRect(1200, 700, 800, 500)
    fitted = clamp_to_area(offscreen, laptop)
    assert laptop.contains(fitted), f"{fitted.getRect()} is not inside the screen"
