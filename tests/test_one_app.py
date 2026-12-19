"""Lattice is one application: one unified studio window, one CLI, one version.

Version 1.0 put three complete windows in three tabs. The studio overhaul replaces that
container with one document: a single canvas, a single source image, a single pipeline and
three base modes. This file proves the architecture the user sees:

* exactly one canvas and one inspector, not a tab widget holding three windows;
* the three modes share the source and the post-effect stack;
* the inspector scrolls rather than growing the window, and the canvas keeps the largest
  share of the width on a laptop;
* one CLI routes to the three engines and ``--version`` answers with one number.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


import numpy as np
import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDockWidget, QStackedWidget, QTabWidget, QWidget

import lattice
from lattice.modes.dither import __version__ as dither_version
from lattice.modes.glitch import __version__ as glitch_version
from lattice.modes.glyph import __version__ as glyph_version
from lattice.registry import get_algorithm, get_effect, list_algorithms, list_effects
from lattice.ui.canvas import PreviewCanvas
from lattice.ui.inspector import Inspector
from lattice.window import MODES, MainWindow, mode_title

EXPECTED_VERSION = "1.1.1"


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    """One application object for the whole module: Qt refuses a second one."""
    app = QApplication.instance()
    return app if isinstance(app, QApplication) else QApplication([])


@pytest.fixture
def window(qapp: QApplication) -> MainWindow:
    """Build the unified studio and stop its worker at teardown."""
    built = MainWindow()
    built.show()
    QApplication.processEvents()
    yield built
    built.shutdown()
    built.close()
    built.deleteLater()
    QApplication.processEvents()


def _gradient(height: int = 32, width: int = 40) -> np.ndarray:
    """Return a deterministic float32 RGB gradient in [0, 1]."""
    ys, xs = np.mgrid[0:height, 0:width].astype(np.float32)
    u = xs / max(1, width - 1)
    v = ys / max(1, height - 1)
    return np.ascontiguousarray(
        np.stack([0.1 + 0.8 * u, 0.1 + 0.8 * v, 0.9 - 0.7 * u * v], axis=2),
        dtype=np.float32,
    )


def test_every_part_of_the_distribution_agrees_on_the_version() -> None:
    """A version whose parts disagree on the number is not a version."""
    versions = {
        "lattice": lattice.__version__,
        "dither": dither_version,
        "glyph": glyph_version,
        "glitch": glitch_version,
    }
    assert versions == dict.fromkeys(versions, EXPECTED_VERSION)


def test_the_window_is_one_canvas_not_three_embedded_windows(window: MainWindow) -> None:
    """The studio owns a QStackedWidget with EmptyState and PreviewCanvas, not mode tabs."""
    central = window.centralWidget()
    assert isinstance(central, QWidget) and not isinstance(central, QStackedWidget)
    stack = window.stack
    assert isinstance(stack, QStackedWidget)
    pages = [stack.widget(index) for index in range(stack.count())]
    assert any(isinstance(page, PreviewCanvas) for page in pages)
    assert window.canvas in pages
    assert window.empty in pages
    assert not hasattr(window, "tabs") or not isinstance(getattr(window, "tabs", None),
                                                        QTabWidget)
    # No QMainWindow is embedded as a page: there is one window, one menu bar.
    assert not any(isinstance(page, MainWindow) for page in pages)


def test_the_mode_bar_offers_three_exclusive_buttons(window: MainWindow) -> None:
    """Dither, Glyph and Glitch are buttons inside #studio_mode_bar."""
    for mode in MODES:
        button = window.mode_bar.button(mode)
        assert button is not None
        assert button.objectName() == f"mode_btn_{mode}"
        assert button.isCheckable()
    window.show_mode("glyph")
    QApplication.processEvents()
    assert window.mode_bar.mode() == "glyph"
    checked = [
        mode for mode in MODES if window.mode_bar.button(mode).isChecked()
    ]
    assert checked == ["glyph"]


def test_mode_shortcuts_and_unknown_modes(window: MainWindow) -> None:
    """Ctrl+1..3 selects a mode; an unknown name raises instead of doing nothing."""
    expected = {"dither": "Ctrl+1", "glyph": "Ctrl+2", "glitch": "Ctrl+3"}
    for mode, shortcut in expected.items():
        action = window.actions[f"mode_{mode}"]
        assert action.shortcut().toString() == shortcut
    with pytest.raises(ValueError, match="unknown mode"):
        window.show_mode("scratch")


def test_switching_mode_keeps_the_same_source_and_effects(window: MainWindow) -> None:
    """The whole point of the studio: an image and its effects survive a base-mode change."""
    source = _gradient()
    window.set_source(source)
    window.effect_stack.add("noise", {"amount": 0.2})
    window.effects_expert.load(window.effect_stack, [])
    window.effect_rows.load(window.effect_stack)
    for mode in MODES:
        window.show_mode(mode)
        QApplication.processEvents()
        assert window.current_mode() == mode
        assert np.array_equal(window.source, source)
        assert window.effect_stack.effect_ids() == ["noise"]
    assert np.array_equal(window.source, source)


def test_each_mode_uses_its_own_base_pipeline(window: MainWindow) -> None:
    """Dither quantises, Glyph draws glyphs, Glitch stays continuous."""
    window.show_mode("dither")
    assert window.spec.algorithm_id is not None
    assert window.spec.palette is not None
    assert window.spec.renderer == "pixel"

    window.show_mode("glyph")
    assert window.spec.algorithm_id is not None
    assert window.spec.palette is not None
    assert window.spec.renderer == "glyph_ramp"

    window.show_mode("glitch")
    assert window.spec.algorithm_id is None
    assert window.spec.palette is None
    assert window.spec.renderer == "pixel"


def test_the_effects_section_stays_visible_in_every_mode(window: MainWindow) -> None:
    """Dither, Glyph and Raw can all stack the shared post-effects live."""
    for mode in MODES:
        window.show_mode(mode)
        QApplication.processEvents()
        assert window.section_effects.isVisible()
        assert window.effect_rows.isVisible()
        assert window.add_effect_button.isVisible()
        # Mode-specific sections come and go; Effects does not.
        assert window.section_dither.isVisible() is (mode == "dither")
        assert window.section_glyph.isVisible() is (mode == "glyph")
        assert window.section_glitch.isVisible() is (mode == "glitch")


def test_loading_the_three_modes_keeps_every_registration() -> None:
    """The registry is global: no mode may drop another's renderers or effects."""
    effects = {entry.id for entry in list_effects()}
    algorithms = {entry.id for entry in list_algorithms()}
    assert effects, "no effect registered at all"
    for name in ("crt", "feedback", "bytemosh", "pixel_sort"):
        assert name in effects, f"effect {name!r} vanished from the registry"
    assert get_effect("crt").id == "crt"
    assert algorithms, "no algorithm registered at all"
    assert get_algorithm(sorted(algorithms)[0]).id == sorted(algorithms)[0]


def test_one_command_line_routes_the_three_modes(capsys: pytest.CaptureFixture[str]) -> None:
    """``lattice <mode> …`` reaches each mode's own command line, unchanged."""
    from lattice import cli

    assert cli.main(["--version"]) == 0
    assert capsys.readouterr().out.strip() == f"lattice {EXPECTED_VERSION}"

    assert cli.main(["--help"]) == 0
    assert "<mode>" in capsys.readouterr().out

    assert cli.main(["nope"]) == 1
    assert "unknown mode" in capsys.readouterr().err

    for mode in MODES:
        assert cli.main([mode, "--help"]) == 0, f"lattice {mode} --help failed"
        out = capsys.readouterr().out.lower()
        assert mode in out or mode_title(mode).lower() in out


def test_the_engine_renders_without_a_display() -> None:
    """A render works in a process that never touches Qt: no engine module imports it."""
    source = np.zeros((16, 24, 3), dtype=np.float32)
    source[..., 0] = np.linspace(0, 1, 24, dtype=np.float32)[None, :]
    from lattice.pipeline import PipelineSpec, render

    out = render(source, PipelineSpec())
    assert out.shape == source.shape
    assert out.dtype == np.uint8


def test_the_theme_resources_ship_with_the_package() -> None:
    """The stylesheet and the four icons are part of the package, not a developer's folder."""
    from lattice.app import RESOURCES, STYLESHEET, stylesheet

    assert STYLESHEET.is_file(), f"stylesheet missing at {STYLESHEET}"
    assert stylesheet().strip(), "the stylesheet is empty"
    for name in ("logo.svg", "icon-app.svg", "icon-dither.svg", "icon-glyph.svg",
                 "icon-glitch.svg"):
        assert (RESOURCES / name).is_file(), f"lattice/resources/{name} is missing"


def test_the_stylesheet_names_every_mode_colour_and_the_studio_widgets() -> None:
    """Each base mode has its accent, and the new studio widgets have a rule."""
    from lattice.app import stylesheet

    sheet = stylesheet()
    for mode, colour in (("dither", "#2EC4B6"), ("glyph", "#9BE15D"), ("glitch", "#E36BFF")):
        assert colour.lower() in sheet.lower(), f"{mode}: {colour} absent du thème"
    for selector in ("#studio_mode_bar", "#bake_button", "#snapshots_button",
                     "QSpinBox#slider_value::up-arrow"):
        assert selector in sheet, f"{selector} has no stylesheet rule"


def test_the_canvas_background_is_a_neutral_grey() -> None:
    """The canvas must not tint the image: R, G and B have to be equal."""
    import inspect

    from PySide6.QtGui import QColor

    from lattice.ui import canvas

    source = inspect.getsource(canvas)
    assert "setBackgroundBrush(QColor(28, 28, 28))" in source
    colour = QColor(28, 28, 28)
    assert colour.red() == colour.green() == colour.blue()


def test_switching_renderer_leaves_no_ghost_widgets(qapp: QApplication) -> None:
    """Rebuilding the option form must destroy the previous rows, labels included."""
    from lattice.ui.renderer_panel import RendererPanel

    panel = RendererPanel()
    selector = panel.selector
    indexes = [i for i in range(selector.count())]
    for index in indexes + indexes:
        selector.setCurrentIndex(index)
        QApplication.processEvents()

    rows = panel.form.rowCount()
    expected = len(panel._widgets) or 1
    assert rows == expected, (
        f"the form holds {rows} rows for {expected} options: leftovers from a previous renderer"
    )
    if not panel._widgets:
        return
    labels = [panel.form.itemAt(i, panel.form.ItemRole.LabelRole).widget().text()
              for i in range(rows)]
    assert len(labels) == len(set(labels)), f"duplicate labels in the form: {labels}"


def test_there_is_one_inspector_dock_on_the_right(window: MainWindow) -> None:
    """One panel width, one right-hand dock, whatever the base mode."""
    docks = [dock for dock in window.findChildren(QDockWidget)
             if dock.objectName() == "panel_dock"]
    assert len(docks) == 1
    dock = docks[0]
    assert window.dock is dock
    assert window.dockWidgetArea(dock) == Qt.DockWidgetArea.RightDockWidgetArea
    assert dock.minimumWidth() >= 320
    assert isinstance(window.inspector, Inspector)


def test_the_inspector_scrolls_instead_of_stretching_the_window(window: MainWindow) -> None:
    """A short laptop screen scrolls the inspector; it never grows the window."""
    window.resize(1024, 600)
    window.show_mode("dither")
    QApplication.processEvents()
    inspector = window.inspector
    assert inspector.widgetResizable(), "the inspector is not in a scrolling viewport"
    assert inspector.verticalScrollBarPolicy() != Qt.ScrollBarPolicy.ScrollBarAlwaysOff
    assert window.height() <= 600, f"the window refuses to shrink below {window.height()}"
    assert inspector.verticalScrollBar().maximum() > 0, (
        "the inspector page fits at the minimum height: this test no longer proves anything"
    )


def test_the_canvas_keeps_the_largest_share_of_the_window(window: MainWindow) -> None:
    """The image is the subject: the canvas must be wider than the inspector."""
    window.set_source(_gradient())
    window.resize(1440, 900)
    window.show_mode("dither")
    QApplication.processEvents()
    canvas = window.canvas.width()
    assert canvas > window.dock.width(), (
        f"canvas {canvas} is not wider than the inspector {window.dock.width()}"
    )
    assert canvas > window.width() // 2, (
        f"canvas {canvas} holds less than half of a {window.width()}-pixel window"
    )


def test_the_window_fits_a_laptop_screen(window: MainWindow) -> None:
    """1366x768 is the target: the whole interface must fit without losing its bottom edge."""
    window.resize(1366, 768)
    QApplication.processEvents()
    assert window.height() <= 768, f"the window refuses to shrink below {window.height()}"
    assert window.minimumSizeHint().height() <= 768, (
        f"the interface needs {window.minimumSizeHint().height()} pixels of height"
    )
    for mode in MODES:
        window.show_mode(mode)
        QApplication.processEvents()
        assert window.height() <= 768, f"{mode} pushed the window to {window.height()} pixels"


def test_the_french_window_fits_a_laptop_width(qapp: QApplication) -> None:
    """French labels are longer: they must not push the minimum width past 1200 px."""
    from PySide6.QtGui import QFontInfo

    from lattice.app import stylesheet
    from lattice.i18n import current_language, set_language

    previous = current_language()
    set_language("fr")
    qapp.setStyleSheet(stylesheet())
    built = MainWindow()
    try:
        if not QFontInfo(built.font()).family():
            pytest.skip(
                "Qt offscreen on this platform has no font database "
                "(dummy 12 px/glyph metrics cannot measure label widths)"
            )
        built.show()
        built.set_source(_gradient(64, 512))
        built.effect_stack.add("noise", {"amount": 0.2})
        built.effects_expert.load(built.effect_stack, [])
        built.effect_rows.load(built.effect_stack)
        built._sync_all()
        built.indicator.set_preset("01_vhs_ep.json")
        built.indicator.pipeline_changed()
        built.set_connection_state("disconnected")
        QApplication.processEvents()
        width = built.minimumSizeHint().width()
        assert width <= 1200, f"the French interface needs {width} px"
        built.resize(1024, 600)
        QApplication.processEvents()
        assert built.width() <= 1024, f"the window refuses to shrink below {built.width()}"
    finally:
        set_language(previous)
        qapp.setStyleSheet("")
        built.shutdown()
        built.close()
        built.deleteLater()
        QApplication.processEvents()


def test_fullscreen_can_be_entered_and_left(window: MainWindow) -> None:
    """F11 toggles fullscreen, Escape only works while in it, and the check state follows."""
    assert not window.fullscreen_action.isChecked()
    assert not window.leave_fullscreen.isEnabled(), (
        "Escape must not shadow fields while not fullscreen"
    )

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
    """A window saved on a large monitor must not reopen off-screen on a laptop."""
    from PySide6.QtCore import QRect

    from lattice.ui.screen import clamp_to_area

    laptop = QRect(0, 0, 1366, 768)
    huge = QRect(0, 0, 2560, 1440)
    fitted = clamp_to_area(huge, laptop)
    assert fitted.width() <= 1366 and fitted.height() <= 768
    assert laptop.contains(fitted)

    offscreen = QRect(1200, 700, 800, 500)
    fitted = clamp_to_area(offscreen, laptop)
    assert laptop.contains(fitted), f"{fitted.getRect()} is not inside the screen"


def test_the_drag_and_drop_accepts_image_files(window: MainWindow) -> None:
    """The window advertises drag and drop, which is how an image enters the studio."""
    assert window.acceptDrops()
    assert isinstance(window.centralWidget(), QWidget)
