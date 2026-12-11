"""Tests for the shared RendererPanel inside the Dither and Glitch windows (tasks 4.1-4.3).

The widget itself is covered where it lives (``tests/test_ui_shared.py``); what these tests
hold is the wiring D5 asks for: each window shows the one panel, a user change reaches
``spec.renderer`` and ``spec.renderer_style`` and asks for a preview, a preset round trips the
renderer pair through load, and a Glitch preset that names no renderer still reloads as
``pixel`` and renders the very bytes it rendered before the panel existed.

The last claim is the delicate one: the panel selects the first registered renderer when it is
built, so a window that reads the spec back from it without showing the spec first would
silently switch a renderer-less preset away from ``pixel``. The byte comparison is what makes
that regression impossible to miss.
"""

from __future__ import annotations

import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from collections.abc import Iterator  # noqa: E402
from pathlib import Path  # noqa: E402

import numpy as np  # noqa: E402
import pytest  # noqa: E402
from PySide6.QtCore import QSettings  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QScrollArea,
    QSpinBox,
    QWidget,
)

from lattice.bridge.photocraft import PhotoCraftClient  # noqa: E402
from lattice.cell import list_renderers  # noqa: E402
from lattice.modes.dither.ui import main_window as dither_window  # noqa: E402
from lattice.modes.glitch import presets as glitch_presets  # noqa: E402
from lattice.modes.glitch.window import PANEL_TABS as GLITCH_TABS  # noqa: E402
from lattice.modes.glitch.window import MainWindow as GlitchWindow  # noqa: E402
from lattice.renderers import options as option_tools  # noqa: E402
from lattice.ui import worker as worker_module  # noqa: E402
from lattice.ui.renderer_panel import RendererPanel  # noqa: E402
from lattice.ui.scrolling import page_of  # noqa: E402

SHIPPED_GLITCH = Path(glitch_presets.__file__).resolve().parent / "presets"
RICH_RENDERER = "braille"  # a renderer the option table names, so the form has rows


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    """Return the shared offscreen QApplication."""
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        app = QApplication([])
    return app


@pytest.fixture
def offline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep both windows away from the real PhotoCraft app and the real settings store."""

    def settings(*_args: object, **_kwargs: object) -> QSettings:
        return QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)

    monkeypatch.setattr(dither_window, "QSettings", settings)
    monkeypatch.setattr(PhotoCraftClient, "discover", lambda *args, **kwargs: None)
    monkeypatch.setattr(worker_module, "version_status", lambda: "tested")
    monkeypatch.setattr(worker_module, "installed_photocraft_version", lambda: None)


class FakeDialogs:
    """Stand-in for QFileDialog that returns the scripted save path."""

    save_path = ""

    @classmethod
    def getSaveFileName(cls, parent: object, title: str, directory: str,
                        filters: str) -> tuple[str, str]:
        """Return the scripted save path."""
        return (cls.save_path, "")

    @classmethod
    def getOpenFileName(cls, parent: object, title: str, directory: str,
                        filters: str) -> tuple[str, str]:
        """Return an empty path: these tests never open an image through a dialog."""
        return ("", "")


@pytest.fixture
def dither(
    qapp: QApplication, offline: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> Iterator[dither_window.MainWindow]:
    """Return a shown Dither window whose preset tiers live under tmp_path."""
    monkeypatch.setattr(dither_window, "PRESET_DIR", tmp_path / "shipped")
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "appdata"))
    monkeypatch.setattr(dither_window, "QFileDialog", FakeDialogs)
    window = dither_window.MainWindow()
    window.show()
    qapp.processEvents()
    yield window
    window.close()
    qapp.processEvents()


@pytest.fixture
def glitch(qapp: QApplication, tmp_path: Path) -> Iterator[GlitchWindow]:
    """Return a shown Glitch window on an isolated preset tier."""
    window = GlitchWindow(preset_dirs=(SHIPPED_GLITCH, tmp_path / "user"))
    window._settings = QSettings(str(tmp_path / "glitch.ini"), QSettings.Format.IniFormat)
    window.show()
    qapp.processEvents()
    yield window
    window.shutdown()
    window.close()
    qapp.processEvents()


def _option_widgets(panel: RendererPanel) -> list[QWidget]:
    """Return the labels and fields currently in the panel's form, the layout excluded."""
    return [child for child in panel.host.children() if isinstance(child, QWidget)]


def _another_renderer(panel: RendererPanel) -> str:
    """Return a renderer other than the selected one, preferring one the table names."""
    names = [name for name in panel.renderers() if name != panel.current()]
    named = [name for name in names if option_tools.specs_for(name)]
    assert named, "no renderer carries options any more"
    return named[0]


def test_the_dither_window_shows_the_shared_renderer_panel(
    dither: dither_window.MainWindow,
) -> None:
    """Dither offers the one panel in its right column, listing every registered renderer."""
    panel = dither.renderer_panel
    assert isinstance(panel, RendererPanel)
    assert page_of(dither.tabs, dither.tab_index("Renderer")) is panel
    assert panel.renderers() == list_renderers()
    # The window opens on its own spec's renderer, never on the panel's first alphabetical one.
    assert (panel.current(), dither.spec.renderer) == ("pixel", "pixel")


def test_choosing_a_renderer_writes_the_spec_and_asks_for_a_preview(
    dither: dither_window.MainWindow, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A choice in the selector reaches both spec fields and requests one preview."""
    previews: list[int] = []
    monkeypatch.setattr(dither, "_request_preview", lambda: previews.append(1))
    panel = dither.renderer_panel
    chosen = _another_renderer(panel)

    panel.selector.setCurrentIndex(panel.selector.findData(chosen))

    assert dither.spec.renderer == chosen == panel.current()
    assert dither.spec.renderer_style == {}
    assert previews == [1]


def _drive_one_option(panel: RendererPanel, name: str) -> dict:
    """Select name, move one of its fields off its default, and return the style it writes.

    Only the widget kinds whose value ``clean()`` keeps are driven: a text field needs a valid
    colour or ramp, and this test is about the wiring, not about the validator.
    """
    panel.set_renderer(name)
    for spec in option_tools.specs_for(name):
        widget = panel.option_widget(spec.key)
        value: object
        if isinstance(widget, QCheckBox):
            value = not bool(spec.default)
            widget.setChecked(value)
        elif isinstance(widget, QComboBox):
            value = next((choice for choice in spec.choices if choice != spec.default), "")
            if not value:
                continue
            widget.setCurrentIndex(widget.findData(value))
        elif isinstance(widget, (QSpinBox, QDoubleSpinBox)):
            step = float(spec.step or 1.0)
            value = float(spec.default) + step  # type: ignore[arg-type]
            if spec.maximum is not None and value > float(spec.maximum):
                value = float(spec.default) - step  # type: ignore[arg-type]
            if spec.minimum is not None and value < float(spec.minimum):
                continue
            if isinstance(widget, QSpinBox):
                value = int(value)
            widget.setValue(value)  # type: ignore[arg-type]
        else:
            continue
        return option_tools.clean(name, {spec.key: value})
    return {}


def test_an_option_edit_reaches_the_spec_style(
    dither: dither_window.MainWindow, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Editing one field of the chosen renderer writes the style and requests a preview."""
    previews: list[int] = []
    monkeypatch.setattr(dither, "_request_preview", lambda: previews.append(1))
    panel = dither.renderer_panel
    assert dither.spec.renderer_style == {}

    chosen, style = "", {}
    for name in [name for name in panel.renderers() if name != panel.current()]:
        chosen, style = name, _drive_one_option(panel, name)
        if style:
            break

    assert style, "no renderer option could be moved off its default"
    assert dither.spec.renderer == chosen == panel.current()
    assert dither.spec.renderer_style == style
    assert previews, "an option edit must ask for a preview"


def test_saving_and_reloading_a_preset_round_trips_renderer_and_style(
    dither: dither_window.MainWindow, tmp_path: Path,
) -> None:
    """Save writes the renderer pair back, and loading the file shows it again (D5)."""
    panel = dither.renderer_panel
    style = option_tools.clean(RICH_RENDERER, {"threshold": 0.25})
    assert style, "the chosen renderer has no option to round trip"
    panel.set_renderer(RICH_RENDERER, style)
    dither._rebuild_spec()
    assert dither.spec.renderer == RICH_RENDERER

    target = tmp_path / "appdata" / "LatticeDither" / "presets" / "round_trip.json"
    FakeDialogs.save_path = str(target)
    dither.presets.save_dialog()
    assert target.is_file(), f"the window did not write {target}"
    written = json.loads(target.read_text(encoding="utf-8"))
    assert written["renderer"] == RICH_RENDERER
    assert written["renderer_style"] == style

    panel.set_renderer("pixel", {})
    dither.presets.apply(target)
    assert (dither.spec.renderer, panel.current()) == (RICH_RENDERER, RICH_RENDERER)
    assert dither.spec.renderer_style == style
    assert panel.style_options() == style
    field = panel.option_widget("threshold")
    assert isinstance(field, QDoubleSpinBox) and field.value() == 0.25, (
        "the loaded style must be shown in the field, not only held in the dict")


def test_the_glitch_window_shows_the_same_panel_and_defaults_to_pixel(
    glitch: GlitchWindow,
) -> None:
    """Glitch shows the one shared panel and opens on the renderer its default spec names."""
    panel = glitch.renderer_panel
    assert isinstance(panel, RendererPanel)
    assert panel.renderers() == list_renderers()
    assert (panel.current(), glitch.spec.renderer) == ("pixel", "pixel")
    # The renderer now sits in the ADVANCED drawer of the inspector, beside the panel tabs;
    # the tabs keep the four pages the suite and the user know.
    assert [glitch.tabs.tabText(i) for i in range(glitch.tabs.count())] == list(GLITCH_TABS)
    advanced = glitch.inspector.sections["advanced"]
    assert advanced.body.isAncestorOf(glitch.tabs)
    assert advanced.body.isAncestorOf(panel), "the renderer panel is not in the inspector"


def _image() -> np.ndarray:
    """Return a small deterministic float32 RGB image."""
    ramp = np.linspace(0.0, 1.0, 24, dtype=np.float32)
    return np.ascontiguousarray(np.repeat(ramp[None, :, None], 16, axis=0).repeat(3, axis=2))


def test_a_glitch_preset_without_a_renderer_reloads_as_pixel_and_renders_the_same_bytes(
    glitch: GlitchWindow, tmp_path: Path,
) -> None:
    """A renderer-less preset reloads as pixel and its render is byte-identical (L20, D5).

    Glitch is continuous: it carries ``renderer`` in the preset but its render path draws no
    cells, so the bytes are what tells us nothing *else* of the spec moved. That is why the
    whole spec is compared first — a panel that had leaked its own first alphabetical renderer
    would show extra style options here and still draw the same pixels.
    """
    source = SHIPPED_GLITCH / "01_vhs_sp.json"
    data = json.loads(source.read_text(encoding="utf-8"))
    data.pop("renderer", None)
    stripped = tmp_path / "no_renderer.json"
    stripped.write_text(json.dumps(data), encoding="utf-8")
    assert "renderer" not in data, "the shipped preset dropped nothing to test"
    preset = glitch_presets.read_preset(stripped)
    assert preset.renderer.get("name") == "pixel", "a renderer-less preset must read as pixel"
    # The spec the preset describes on its own, never shown to any panel: the reference.
    untouched = glitch_presets.spec_of(preset)
    assert untouched.renderer == "pixel"

    glitch.apply_preset(preset)
    assert glitch.spec.renderer == "pixel" == glitch.renderer_panel.current()
    assert glitch.spec.renderer_style == untouched.renderer_style
    assert glitch.spec == untouched

    image = _image()
    assert glitch.render_full(image, untouched).tobytes() == (
        glitch.render_full(image, glitch.spec).tobytes())


def test_switching_renderer_twice_keeps_one_set_of_option_widgets(
    dither: dither_window.MainWindow,
) -> None:
    """Rebuilding the form must not stack a second set of labels over the first.

    The bug this guards: the form emptied itself with ``takeAt`` instead of ``removeRow``, so
    three renderer changes left three sets of labels alive and the screen showed two
    "Background" labels with a ghost field over the ramp.
    """
    panel = dither.renderer_panel
    named = [name for name in panel.renderers() if option_tools.specs_for(name)][:2]
    assert len(named) == 2, "fewer than two renderers carry options"

    counts: dict[str, tuple[int, int]] = {}
    for name in (*named, *named, named[0]):
        panel.set_renderer(name)
        expected = len(option_tools.specs_for(name))
        assert panel.form.rowCount() == expected, f"{name} left {panel.form.rowCount()} rows"
        assert len(_option_widgets(panel)) == 2 * expected, f"{name} left ghost widgets"
        counts.setdefault(name, (panel.form.rowCount(), len(_option_widgets(panel))))
    for name, (rows, widgets) in counts.items():
        assert (rows, widgets) == (len(option_tools.specs_for(name)),
                                   2 * len(option_tools.specs_for(name)))


def test_the_dither_window_still_fits_a_1280x800_screen(
    qapp: QApplication, dither: dither_window.MainWindow,
) -> None:
    """Measured, not believed: the fourth panel must not push the window off a laptop screen.

    The window is the one that regressed before (commit f6508d1): the bottom edge, status bar
    included, has to stay inside 800 pixels, and nothing may raise the floor it can shrink to.
    The four panel tabs now all sit in the inspector's one scrolling page, so a taller panel
    costs a scrollbar and never the bottom edge.
    """
    dither.resize(1280, 800)
    qapp.processEvents()
    assert dither.height() <= 800, f"the window grew to {dither.height()} pixels"
    assert dither.minimumSizeHint().height() <= 800, (
        f"the interface needs {dither.minimumSizeHint().height()} pixels of height")
    assert dither.statusBar().geometry().bottom() < 800, "the status bar sits off-screen"
    inspector = dither.inspector
    assert isinstance(inspector, QScrollArea)
    assert inspector.widgetResizable(), "the inspector page does not scroll"
    assert inspector.page.isAncestorOf(dither.tabs), (
        "the panel tabs are outside the scrolling page, so their height reaches the window")
