"""Tests of the unified studio pipeline, Bake and the small visual fixes of Lot 1."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import copy
import json
import time

import numpy as np
import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QLabel,
    QLineEdit,
    QToolButton,
)

import lattice.dither  # noqa: F401
import lattice.effects  # noqa: F401
import lattice.renderers  # noqa: F401
from lattice import color
from lattice.modes.dither.preprocess import descreen, detect_grid, snap_to_grid
from lattice.modes.glitch.effect_rows import EffectRows
from lattice.modes.glitch.stack import EffectStack
from lattice.modes.glyph import presets as glyph_presets
from lattice.pipeline import EffectInstance, PaletteSpec, PipelineSpec, render
from lattice.ui.inspector import IntSlider, Switch
from lattice.ui.studio_worker import (
    StudioRenderContext,
    StudioWorker,
    render_studio_rgb8,
)
from lattice.window import MIN_GRID_CONFIDENCE, MainWindow


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    """Return the shared offscreen QApplication."""
    app = QApplication.instance()
    return app if isinstance(app, QApplication) else QApplication([])


@pytest.fixture
def window(qapp: QApplication) -> MainWindow:
    """Build an isolated studio window and stop its worker at teardown."""
    built = MainWindow()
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
        np.stack([0.1 + 0.8 * u, 0.1 + 0.8 * v, 0.9 - 0.7 * u * v], axis=2),
        dtype=np.float32,
    )


# --- 1. Unified pipeline ----------------------------------------------------------


def test_context_free_render_is_exactly_the_shared_pipeline() -> None:
    """With no mask or stream, the studio path delegates to lattice.pipeline.render."""
    image = _gradient()
    spec = PipelineSpec(
        pixel_size=2,
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="gameboy"),
    )
    assert np.array_equal(
        render_studio_rgb8(image, spec), render(image, spec)
    )


def test_dither_plus_post_effect_renders_the_stack_after_the_base() -> None:
    """A Dither base and a post-effect combine: the effect visibly changes the render."""
    image = _gradient()
    base = PipelineSpec(
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="bw"),
        post_effects=[],
    )
    with_effect = copy.deepcopy(base)
    with_effect.post_effects = [EffectInstance("channel_shift", {"amount": 12.0})]
    context = StudioRenderContext(mask_ids=(None,), streams=(1234,), seed=with_effect.seed)
    without = render_studio_rgb8(image, base, context=context)
    rendered = render_studio_rgb8(image, with_effect, context=context)
    assert rendered.shape == without.shape
    assert not np.array_equal(rendered, without)


def test_glyph_plus_post_effect_renders_the_stack_after_the_base() -> None:
    """A Glyph base and a post-effect combine through the same path."""
    image = _gradient(40, 40)
    base = PipelineSpec(
        pixel_size=8,
        renderer="glyph_ramp",
        renderer_style={"ramp": "@%#*+=-:. "},
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="gameboy"),
    )
    with_effect = copy.deepcopy(base)
    with_effect.post_effects = [EffectInstance("noise", {"amount": 0.4})]
    context = StudioRenderContext(mask_ids=(None,), streams=(99,), seed=with_effect.seed)
    without = render_studio_rgb8(image, base, context=context)
    rendered = render_studio_rgb8(image, with_effect, context=context)
    assert rendered.shape == without.shape
    assert not np.array_equal(rendered, without)


def test_glitch_effect_respects_a_mask() -> None:
    """A zero mask leaves the image untouched; a one mask applies the effect everywhere."""
    image = _gradient()
    spec = PipelineSpec(
        algorithm_id=None,
        palette=None,
        post_effects=[EffectInstance("noise", {"amount": 1.0})],
    )
    zero = np.zeros(image.shape[:2], dtype=np.float32)
    ones = np.ones(image.shape[:2], dtype=np.float32)
    base = render_studio_rgb8(image, spec, context=StudioRenderContext(streams=(7,), seed=0))
    masked_zero = render_studio_rgb8(
        image,
        spec,
        context=StudioRenderContext(
            mask_ids=("m",), masks={"m": zero}, streams=(7,), seed=0
        ),
    )
    masked_ones = render_studio_rgb8(
        image,
        spec,
        context=StudioRenderContext(
            mask_ids=("m",), masks={"m": ones}, streams=(7,), seed=0
        ),
    )
    raw = color.to_rgb8(image)
    assert np.array_equal(masked_zero, raw)
    assert np.array_equal(masked_ones, base)
    assert not np.array_equal(base, raw)


def test_missing_mask_in_context_is_a_clean_error() -> None:
    """A mask id the context does not carry is refused instead of silently ignored."""
    image = _gradient()
    spec = PipelineSpec(
        algorithm_id=None,
        palette=None,
        post_effects=[EffectInstance("noise", {"amount": 0.2})],
    )
    context = StudioRenderContext(mask_ids=("absent",), masks={}, streams=(1,), seed=0)
    with pytest.raises(ValueError, match="absent"):
        render_studio_rgb8(image, spec, context=context)


def test_studio_worker_accepts_source_and_context(qapp: QApplication) -> None:
    """The worker holds an immutable source and the mask/stream snapshot it renders with."""
    worker = StudioWorker()
    image = _gradient(8, 8)
    worker.set_source(image)
    assert worker.source() is not None and worker.source().shape == image.shape
    context = StudioRenderContext(mask_ids=(None,), streams=(3,), seed=1)
    worker.set_context(context)
    assert worker._context is context


# --- 2. Bake, undo, restore --------------------------------------------------------


def test_bake_to_source_undo_and_restore_original(window: MainWindow) -> None:
    """Bake commits the render; undo restores the document; restore returns the file."""
    source = _gradient(24, 32)
    window.set_source(source)
    window.show_mode("dither")
    window.effect_stack.add("noise", {"amount": 0.2})
    window.effects_expert.load(window.effect_stack, [])
    window.spec.brightness = 0.25
    expected = window.render_current_full()
    assert expected is not None

    assert window.bake_to_source() is True
    assert np.array_equal(
        window.source,
        np.ascontiguousarray(expected.astype(np.float32) / np.float32(255.0)),
    )
    assert window.effect_stack.effect_ids() == []
    assert window.spec.post_effects == []
    assert window.spec.brightness == 0.0
    assert window.spec.gamma == 1.0

    assert window.undo() is True
    assert window.current_mode() == "dither"
    assert np.array_equal(window.source, source)
    assert window.effect_stack.effect_ids() == ["noise"]
    assert window.spec.brightness == pytest.approx(0.25)

    assert window.bake_to_source() is True
    assert window.restore_original_source() is True
    assert np.array_equal(window.source, source)


def test_mode_switch_preserves_source_effects_and_undo(window: MainWindow) -> None:
    """The same document survives Dither -> Glyph -> Glitch -> Dither."""
    source = _gradient()
    window.set_source(source)
    window.effect_stack.add("channel_shift", {"amount": 6.0})
    window.effects_expert.load(window.effect_stack, [])
    for mode in ("dither", "glyph", "glitch", "dither"):
        window.show_mode(mode)
        QApplication.processEvents()
        assert np.array_equal(window.source, source)
        assert window.effect_stack.effect_ids() == ["channel_shift"]
        assert window.actions["undo"].isEnabled()


# --- 3. Labels, bottom bar and visual fixes ---------------------------------------


def test_new_look_and_vary_labels_and_tooltips(window: MainWindow) -> None:
    """The exploration actions say what they do, in plain words."""
    from lattice.i18n import tr

    assert window.actions["randomize"].text() == tr("Randomize")
    assert window.actions["mutate"].text() == tr("Vary")
    assert tr("Ctrl+Shift+M") in window.actions["randomize"].toolTip()
    assert tr("Ctrl+M") in window.actions["mutate"].toolTip()
    assert window.actions["randomize"].shortcut().toString() == "Ctrl+Shift+M"
    assert window.actions["mutate"].shortcut().toString() == "Ctrl+M"


def test_snapshots_button_is_visible_in_the_bottom_bar(window: MainWindow) -> None:
    """BottomBar builds a real #snapshots_button, next to Randomize and Vary."""
    button = window.bottom_bar.findChild(QToolButton, "snapshots_button")
    assert button is not None
    assert button.isVisible()
    assert button.text()
    assert button.isCheckable()
    assert window.actions["snapshots"] is not None
    # The tooltip lives on the QAction so pressing the button never erases it.
    assert window.actions["snapshots"].toolTip()
    assert button.toolTip() == window.actions["snapshots"].toolTip()


def test_int_slider_value_box_keeps_its_digits_visible(qapp: QApplication) -> None:
    """The arrows are QSS-zeroed, not removed natively: the line edit keeps its width."""
    slider = IntSlider("Amount", 0, 100, 50)
    try:
        slider.resize(280, 50)
        slider.show()
        QApplication.processEvents()
        line = slider.box.findChild(QLineEdit)
        assert line is not None, "the spin box has no line edit"
        assert line.width() >= 30, f"the digits collapsed to {line.width()} px"
        # NoButtons collapsed the line edit under Fusion: the buttons stay, 0 px wide.
        assert slider.box.buttonSymbols() == QAbstractSpinBox.ButtonSymbols.UpDownArrows
    finally:
        slider.close()


def test_effect_rows_take_the_active_mode_colour(window: MainWindow) -> None:
    """Effect switches use the mode accent instead of a hardcoded orange."""
    rows = EffectRows()
    stack = EffectStack()
    stack.add("noise", {"amount": 0.1})
    rows.load(stack)
    rows.set_mode_color("glyph")
    switches = rows.findChildren(Switch)
    assert switches
    assert switches[0].on_color.name() == "#9be15d"
    window.show_mode("glitch")
    assert window.effect_rows._mode_color == "#E36BFF"
    window.show_mode("dither")
    assert window.effect_rows._mode_color == "#2EC4B6"


# --- 4. Presets adopt their mode ---------------------------------------------------


def test_loading_a_glyph_preset_switches_to_glyph(window: MainWindow) -> None:
    """A glyph preset adopts its renderer, its palette and the Glyph base mode."""
    preset = glyph_presets.SHIPPED_PRESET_DIR / "01_ascii_gameboy.json"
    assert preset.is_file()
    assert window._load_preset_path(preset) is True
    assert window.current_mode() == "glyph"
    assert window.spec.renderer == "glyph_ramp"
    assert window.spec.palette is not None


def test_loading_a_glitch_preset_switches_to_glitch(window: MainWindow) -> None:
    """A continuous preset adopts the Glitch base mode and its effect stack."""
    from lattice.modes.glitch import presets as glitch_presets

    preset = glitch_presets.SHIPPED_PRESET_DIR / "01_vhs_sp.json"
    assert preset.is_file()
    assert window._load_preset_path(preset) is True
    assert window.current_mode() == "glitch"
    assert window.spec.algorithm_id is None and window.spec.palette is None


def test_loading_a_dither_starter_switches_to_dither(window: MainWindow) -> None:
    """A quantising preset adopts the Dither base mode and its algorithm."""
    from lattice.presets import shipped_preset_dir

    preset = shipped_preset_dir() / "starter" / "dither_01_gameboy_bayer8.json"
    assert preset.is_file()
    assert window._load_preset_path(preset) is True
    assert window.current_mode() == "dither"
    assert window.spec.algorithm_id == "bayer_8"


# --- 5. Undo image history: no copy, no drift, no lost plane -----------------------


def _write_png(path, image: np.ndarray) -> None:
    """Write a float32 RGB image as an 8-bit PNG the loader can read back."""
    color.to_pil(color.to_rgb8(image)).save(path, format="PNG")


def test_open_a_then_b_undo_keeps_b(window: MainWindow, tmp_path) -> None:
    """Undo after adding an effect lands on the second image, never the first one."""
    first = _gradient(24, 32)
    second = np.ascontiguousarray(np.clip(1.0 - first, 0.0, 1.0))
    path_a, path_b = tmp_path / "a.png", tmp_path / "b.png"
    _write_png(path_a, first)
    _write_png(path_b, second)

    assert window.open_path(path_a) is True
    assert window.open_path(path_b) is True
    opened_b = window.source.copy()
    assert not np.array_equal(opened_b, first)
    window._add_effect("noise")
    assert np.array_equal(window.source, opened_b)

    assert window.undo() is True
    assert np.array_equal(window.source, opened_b), "undo reverted to the first image"
    assert window.effect_stack.effect_ids() == []


def test_undo_of_bake_restores_source_prepared_masks_and_render(window: MainWindow) -> None:
    """Bake is one undo step away from the exact pre-bake document, planes included."""
    source = _gradient(32, 40)
    window.set_source(source)
    window.show_mode("dither")
    window._add_effect("channel_shift")
    mask_id = window.mask_panel.new_mask()
    assert mask_id is not None
    window.effect_stack.set_mask(mask_id=mask_id, index=0)
    window.mask_panel.generate("fill")
    window.spec.brightness = 0.2
    plane_before = window.mask_panel.planes()[mask_id].copy()
    render_before = window.render_current_full()
    assert render_before is not None

    assert window.bake_to_source() is True
    assert window.mask_panel.mask_ids() == []
    assert window.source is not None and not np.array_equal(window.source, source)

    assert window.undo() is True
    assert window.current_mode() == "dither"
    assert np.array_equal(window.source, source), "the pre-bake source was not restored"
    assert window.prepared_source is not None
    assert np.array_equal(window.prepared_source, source), "prepared source did not follow"
    assert window.mask_panel.mask_ids() == [mask_id], "the painted mask was lost"
    assert np.allclose(window.mask_panel.planes()[mask_id], plane_before)
    render_after = window.render_current_full()
    assert render_after is not None
    assert np.array_equal(render_after, render_before), "the restored render differs"


def test_ten_edits_share_one_source_array(window: MainWindow) -> None:
    """A history entry holds a revision holder, never a copy of the image."""
    window.set_source(_gradient(512, 512))
    window._record_state()
    source = window.source
    for step in range(10):
        window.spec.brightness = (step + 1) / 20.0
        window._record_state()

    entries = window.undo_stack._entries
    assert len(entries) >= 11
    holders = [entry.source_snap for entry in entries if entry.source_snap.array is not None]
    assert holders
    assert all(holder.array is source for holder in holders), "the source was copied"
    assert len({id(holder.array) for holder in holders}) == 1
    # The state equality also has to be cheap: it compares revisions, not pixels.
    assert entries[-1].source_snap == entries[-2].source_snap


def test_locked_streams_survive_undo_without_drifting(window: MainWindow) -> None:
    """A locked module keeps the exact stream it was frozen with, seed changes included."""
    window.set_source(_gradient())
    window._add_effect("noise")
    window.toggle_lock(0, True)
    pinned = window.controller.module_seed_for(0)
    window.reroll()
    window._record_state()
    restored_seed = window.controller.seed
    window.reroll()
    assert window.controller.module_seed_for(0) == pinned

    assert window.undo() is True
    assert window.controller.seed == restored_seed
    assert window.controller.module_seed_for(0) == pinned, "the lock was re-derived"


# --- 6. Modals, one Adjust section, bottom bar fit ---------------------------------


def test_only_one_adjust_section_is_visible_per_mode(window: MainWindow) -> None:
    """Dither, Glyph and Glitch each show exactly their own Adjust block."""
    from lattice.i18n import tr

    title = tr("Adjust").upper()
    for mode in ("dither", "glyph", "glitch"):
        window.show_mode(mode)
        QApplication.processEvents()
        visible = [
            key for key, section in window.inspector.sections.items()
            if section.isVisible() and section._title == title
        ]
        assert visible == [f"{mode}_adjust"], f"{mode} shows {visible}"


def test_unknown_effect_in_a_preset_leaves_the_document_untouched(
    window: MainWindow, tmp_path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bad effect name is a clean error, not a half-loaded preset or a KeyError."""
    preset = glyph_presets.SHIPPED_PRESET_DIR / "01_ascii_gameboy.json"
    data = json.loads(preset.read_text(encoding="utf-8"))
    data["effects"] = [
        {
            "name": "no_such_effect",
            "params": {},
            "enabled": True,
            "mask": None,
            "stage": "post",
        }
    ]
    broken = tmp_path / "unknown.json"
    broken.write_text(json.dumps(data), encoding="utf-8")

    window.set_source(_gradient())
    window.show_mode("dither")
    window._set_algorithm("bayer_4")
    algorithm_before = window.spec.algorithm_id
    messages: list[str] = []
    monkeypatch.setattr(window, "report", lambda message: messages.append(message))

    assert window._load_preset_path(broken) is False
    assert messages and "no_such_effect" in messages[0]
    assert window.spec.algorithm_id == algorithm_before
    assert window.current_mode() == "dither"


# --- 7. Byte parity with lattice.pipeline.render -----------------------------------


def test_studio_render_matches_the_pipeline_byte_for_byte_with_dither_and_noise() -> None:
    """Dither + Noise, no mask, no lock: the studio must return the pipeline's bytes."""
    image = _gradient()
    spec = PipelineSpec(
        pixel_size=2,
        algorithm_id="floyd_steinberg",
        palette=PaletteSpec(source="builtin", name="gameboy"),
    )
    spec.post_effects = [EffectInstance("noise", {"amount": 0.35})]
    expected = render(image, spec)

    assert np.array_equal(render_studio_rgb8(image, spec), expected)
    # The window always ships a context; without masks and without locks it must still
    # delegate, since empty streams now mean "the pipeline's own seeding".
    context = StudioRenderContext(mask_ids=(None,), streams=(), seed=spec.seed)
    assert np.array_equal(render_studio_rgb8(image, spec, context=context), expected)


# --- 8. Expert tabs cannot make the base mode lie ----------------------------------


def _select_renderer(window: MainWindow, name: str) -> None:
    """Pick a renderer the way a user does, so the panel emits its changed signal."""
    selector = window.renderer_panel.selector
    index = selector.findData(name)
    assert index >= 0, f"{name!r} is not offered"
    selector.setCurrentIndex(index)
    QApplication.processEvents()


def test_choosing_a_glyph_renderer_switches_to_glyph_and_back(window: MainWindow) -> None:
    """The Renderer tab moves the base mode with the renderer it selects."""
    window.show_mode("dither")
    _select_renderer(window, "braille")
    assert window.current_mode() == "glyph"
    assert window.spec.renderer == "braille"

    _select_renderer(window, "pixel")
    assert window.current_mode() == "dither"
    assert window.spec.renderer == "pixel"


def test_choosing_a_ramp_in_glitch_switches_to_glyph(window: MainWindow) -> None:
    """A ramp chosen from the Ramps tab is a Glyph look, so the mode follows it."""
    window.show_mode("glitch")
    window._on_ramp_chosen("classic_10")
    assert window.current_mode() == "glyph"
    assert window.spec.renderer == "glyph_ramp"


def test_glitch_disables_the_quantiser_expert_tabs(window: MainWindow) -> None:
    """Algorithm and Palette cannot apply in Glitch: the tabs say so instead of ignoring."""
    window.show_mode("glitch")
    for key in ("algorithm", "palette"):
        index = window.advanced_tabs.indexOf(window.panels[key])
        assert not window.advanced_tabs.isTabEnabled(index)
        assert window.advanced_tabs.tabToolTip(index)
    window.show_mode("dither")
    for key in ("algorithm", "palette"):
        index = window.advanced_tabs.indexOf(window.panels[key])
        assert window.advanced_tabs.isTabEnabled(index)


def test_palette_expert_receives_the_source_for_extraction(window: MainWindow) -> None:
    """Extract reads the prepared source: the panel is fed in both refresh paths."""
    window.set_source(_gradient())
    assert window.palette_panel._image is not None
    window.show_mode("glitch")
    window.undo()
    assert window.palette_panel._image is not None


# --- 9. Snapshots remember masks ---------------------------------------------------


def test_snapshot_restores_the_masks_it_carries(window: MainWindow) -> None:
    """Restoring a snapshot brings back its mask planes, not just its spec."""
    window.set_source(_gradient(24, 32))
    window._add_effect("noise")
    mask_id = window.mask_panel.new_mask()
    assert mask_id is not None
    window.mask_panel.generate("fill")
    item = window.take_snapshot("masked")
    window.mask_panel.delete_active()
    assert window.mask_panel.mask_ids() == []

    assert window.restore_snapshot(item.id) is True
    assert window.mask_panel.mask_ids() == [mask_id]
    assert np.allclose(window.mask_panel.planes()[mask_id], 1.0)


# --- 10. Preset streams and stages -------------------------------------------------


def test_v3_preset_pins_the_stream_seeds_it_carries(
    window: MainWindow, tmp_path,
) -> None:
    """A per-slot seed in a preset is a pinned stream, not a value to re-derive."""
    preset = glyph_presets.SHIPPED_PRESET_DIR / "01_ascii_gameboy.json"
    data = json.loads(preset.read_text(encoding="utf-8"))
    data["effects"] = [
        {
            "name": "noise",
            "params": {"amount": 0.1},
            "enabled": True,
            "mask": None,
            "stage": "post",
            "seed": 424242,
        }
    ]
    path = tmp_path / "pinned.json"
    path.write_text(json.dumps(data), encoding="utf-8")

    assert window._load_preset_path(path) is True
    assert window.controller.locked() == frozenset({0})
    assert window.controller.module_seed_for(0) == 424242


def test_saving_a_preset_keeps_pre_effects(
    window: MainWindow, tmp_path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Saving the stack must not overwrite the pre-stage effects of the spec."""
    window.set_source(_gradient())
    window.show_mode("glitch")
    window.spec.pre_effects = [EffectInstance("scanlines", {})]
    window._add_effect("noise")
    target = tmp_path / "look.json"
    monkeypatch.setattr(window, "_ask_path", lambda *args, **kwargs: str(target))

    window.save_preset_dialog()

    saved = json.loads(target.read_text(encoding="utf-8"))
    stages = [(entry["stage"], entry["name"]) for entry in saved["effects"]]
    assert ("pre", "scanlines") in stages
    assert ("post", "noise") in stages


# --- 11. Lots 2-4: editable swatches, Script Slayer Glyph, effect picker -----------


def test_editing_a_dither_swatch_materialises_the_builtin_palette(
    window: MainWindow,
) -> None:
    """Editing one built-in swatch keeps the other colours and switches to Custom."""
    window.set_source(_gradient())
    window.show_mode("dither")
    window.spec.palette = PaletteSpec(source="builtin", name="gameboy")
    window._sync_all()
    before = list(window.dither_swatches.colors())
    assert window.dither_swatches.is_editable()
    assert len(before) == 4

    window.dither_swatches.color_edited.emit(1, "#123456")

    assert window.spec.palette is not None
    assert window.spec.palette.source == "custom"
    assert window.spec.palette.colors[1] == "#123456"
    assert window.spec.palette.colors[0] == before[0]
    assert window.spec.palette.colors[2:] == before[2:]
    assert window.dither_swatches.colors() == window.spec.palette.colors


def test_one_click_extract_adopts_the_image_colours(window: MainWindow) -> None:
    """The Extract button runs the extraction and adopts its colours at once."""
    window.set_source(_gradient(64, 64))
    window.show_mode("dither")
    window.simple_extract_k.setValue(8)

    window.simple_extract_button.click()

    assert window.spec.palette is not None
    assert window.spec.palette.source == "custom"
    assert len(window.spec.palette.colors) == 8
    assert window.dither_swatches.colors() == window.spec.palette.colors


def test_switching_to_glyph_opens_the_script_slayer_look(window: MainWindow) -> None:
    """Glyph opens dark, light inked and brightness matched, with its controls shown."""
    window.set_source(_gradient())
    window.show_mode("glyph")
    QApplication.processEvents()

    style = window.spec.renderer_style
    assert window.spec.renderer == "glyph_ramp"
    assert style["bg"] == "#0B0B0C"
    assert style["fg"] == "#EDEDED"
    assert style["mode"] == "fg_colour"
    assert style["brightness_matched"] is True
    assert style["edges"] is False
    assert window.spec.palette is not None
    assert window.spec.palette.name == "pico8"
    for widget in (
        window.glyph_inject_edit,
        window.glyph_font_combo,
        window.glyph_edges_switch,
        window.glyph_use_palette_switch,
        window.glyph_simple_preview,
    ):
        assert widget.isVisible()


def test_glyph_inject_edit_updates_the_renderer_style(window: MainWindow) -> None:
    """Typing in the Inject field writes the characters into the renderer style."""
    window.show_mode("glyph")
    window.glyph_inject_edit.setText("LATTICE")
    window.glyph_inject_edit.textEdited.emit("LATTICE")

    assert window.spec.renderer_style["inject"] == "LATTICE"


def test_contour_edges_switch_reveals_the_threshold_slider(window: MainWindow) -> None:
    """Turning Contour edges on writes the style flag and shows its threshold."""
    window.show_mode("glyph")
    assert not window.glyph_edge_threshold.isVisible()

    window.glyph_edges_switch.setChecked(True)

    assert window.spec.renderer_style["edges"] is True
    assert window.glyph_edge_threshold.isVisible()
    window.glyph_edge_threshold.slider.setValue(40)
    assert window.spec.renderer_style["edge_threshold"] == pytest.approx(0.4)

    window.glyph_edges_switch.setChecked(False)
    assert window.spec.renderer_style["edges"] is False
    assert not window.glyph_edge_threshold.isVisible()


def test_add_effect_opens_the_picker_and_chooses_an_effect(window: MainWindow) -> None:
    """+ Add effect opens the categorized popover, whose row appends the effect."""
    window.show_mode("dither")
    window.add_effect_button.click()
    QApplication.processEvents()
    assert window.effect_picker.isVisible()

    row = window.effect_picker.row_for("noise")
    assert row is not None
    row.choose()
    QApplication.processEvents()

    assert window.effect_stack.effect_ids() == ["noise"]


def test_reordering_effect_rows_is_undoable(window: MainWindow) -> None:
    """A move request reorders the stack, records history and undo restores it."""
    window.show_mode("dither")
    window._add_effect("noise")
    window._add_effect("scanlines")
    assert window.effect_stack.effect_ids() == ["noise", "scanlines"]

    window.effect_rows.move_requested.emit(0, 1)

    assert window.effect_stack.effect_ids() == ["scanlines", "noise"]
    assert window.undo() is True
    assert window.effect_stack.effect_ids() == ["noise", "scanlines"]


def test_assigning_a_mask_from_a_row_updates_the_slot(window: MainWindow) -> None:
    """A mask chosen on a card lands on the stack slot and survives a sync."""
    window.set_source(_gradient())
    window.show_mode("dither")
    window._add_effect("noise")
    mask_id = window.mask_panel.new_mask()
    assert mask_id is not None

    window.effect_rows.mask_changed.emit(0, mask_id)

    assert window.effect_stack.mask_ids()[0] == mask_id
    assert window.effect_rows.cards[0].mask_id == mask_id


# --- 12. Final polish regression tests -------------------------------------------


def test_inspector_page_never_crushes_section_titles(window: MainWindow) -> None:
    """The scrolling page keeps a Minimum vertical policy: titles stay >= 12 px tall."""
    from PySide6.QtWidgets import QSizePolicy

    assert (
        window.inspector.page.sizePolicy().verticalPolicy() == QSizePolicy.Policy.Minimum
    )
    window.resize(1024, 640)
    window.show_mode("dither")
    window._add_effect("noise")
    window._add_effect("scanlines")
    QApplication.processEvents()
    visible = [
        section for section in window.inspector.sections.values() if section.isVisible()
    ]
    assert visible
    for section in visible:
        height = section.header.height()
        assert height >= 12, f"{section._title} crushed to {height} px"


def test_quick_angle_button_updates_the_card_angle_slider(window: MainWindow) -> None:
    """Clicking 45 degrees in the Studio merges the value and refreshes the card slider."""
    window.set_source(_gradient())
    window.show_mode("glitch")
    window._add_effect("pixel_sort")
    QApplication.processEvents()
    card = window.effect_rows.cards[0]
    assert card.angle_row is not None
    button_45 = next(
        button for button in card.angle_row.findChildren(QToolButton)
        if button.text() == "45°"
    )
    button_45.click()
    QApplication.processEvents()

    assert window.effect_stack.params_of(0)["angle"] == pytest.approx(45.0)
    angle = card.editors()["angle"]
    assert angle.slider is not None
    # The card was reloaded after the edit, so its slider shows the new bearing.
    assert abs(float(angle.value()) - 45.0) <= 4.0


def test_glyph_inject_edit_keeps_the_cursor_when_the_text_is_unchanged(
    window: MainWindow,
) -> None:
    """A sync that rewrites the same text must not move the cursor to the end."""
    window.show_mode("glyph")
    window.glyph_inject_edit.setText("LATTICE")
    window.glyph_inject_edit.setCursorPosition(3)
    window.spec.renderer_style = {**window.spec.renderer_style, "inject": "LATTICE"}
    window._sync_glyph_controls()
    QApplication.processEvents()
    assert window.glyph_inject_edit.text() == "LATTICE"
    assert window.glyph_inject_edit.cursorPosition() == 3

    # A real change still updates the field.
    window.spec.renderer_style = {**window.spec.renderer_style, "inject": "ABC"}
    window._sync_glyph_controls()
    assert window.glyph_inject_edit.text() == "ABC"


def test_glyph_bg_chip_shows_a_clear_transparent_state(window: MainWindow) -> None:
    """A transparent background wears the Transparent label and a dashed border."""
    from lattice.i18n import tr

    window.show_mode("glyph")
    window.spec.renderer_style = {**window.spec.renderer_style, "bg": "transparent"}
    window._sync_glyph_controls()
    QApplication.processEvents()
    chip = window.glyph_bg_chip
    assert chip.text() == tr("Transparent")
    assert chip.property("chip_color") == "transparent"
    assert "dashed" in chip.styleSheet()

    window.spec.renderer_style = {**window.spec.renderer_style, "bg": "#FFFFFF"}
    window._sync_glyph_controls()
    assert chip.text() == tr("Background")
    assert chip.property("chip_color") == "#FFFFFF"
    assert "dashed" not in chip.styleSheet()


def test_dither_renderer_style_survives_a_mode_round_trip(window: MainWindow) -> None:
    """Leaving Dither for a stroke style and coming back keeps renderer and style."""
    window.set_source(_gradient())
    window.show_mode("dither")
    _select_renderer(window, "stroke")
    assert window.spec.renderer == "stroke"
    style = dict(window.spec.renderer_style)
    style["width"] = 0.75
    window.spec.renderer_style = style

    window.show_mode("glyph")
    assert window.current_mode() == "glyph"
    window.show_mode("dither")
    assert window.current_mode() == "dither"
    assert window.spec.renderer == "stroke"
    assert window.spec.renderer_style.get("width") == pytest.approx(0.75)


def test_loading_a_glyph_preset_preserves_the_prior_dither_look(window: MainWindow) -> None:
    """Loading a Glyph look remembers the Dither settings the user had before."""
    window.set_source(_gradient())
    window.show_mode("dither")
    window._set_algorithm("bayer_4")
    window._set_palette("pico8")

    preset = glyph_presets.SHIPPED_PRESET_DIR / "01_ascii_gameboy.json"
    assert window._load_preset_path(preset) is True
    assert window.current_mode() == "glyph"

    window.show_mode("dither")
    assert window.spec.algorithm_id == "bayer_4"
    assert window.spec.palette is not None and window.spec.palette.name == "pico8"


# --- 13. Lot A: async bake, descreen independence, clarified source fixes ----------


def _wait_for(predicate, timeout: float = 15.0) -> bool:
    """Process events until predicate() is true or the timeout expires."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    QApplication.processEvents()
    return predicate()


def _halftone(side: int = 96, period: int = 5) -> np.ndarray:
    """Return a synthetic print scan: a dot screen with no pixel-art lattice."""
    ys, xs = np.mgrid[0:side, 0:side].astype(np.float32)
    dots = ((xs % period) == 0) & ((ys % period) == 0)
    return np.ascontiguousarray(
        np.stack([0.55 + 0.35 * dots] * 3, axis=2), dtype=np.float32
    )


def _pixel_art(cell: int = 6, blocks: int = 8) -> np.ndarray:
    """Return upscaled pixel art: 6 px cells with softened edges, confidence 0.95."""
    rng = np.random.default_rng(7)
    logical = rng.integers(0, 2, size=(blocks, blocks)).astype(np.float32)
    big = np.kron(logical, np.ones((cell, cell), dtype=np.float32))
    edge = big.copy()
    edge[:, cell - 1] = 0.5 * (big[:, cell - 1] + big[:, cell])
    return np.ascontiguousarray(
        np.stack([edge, 1.0 - edge, np.full_like(edge, 0.5)], axis=2), dtype=np.float32
    )


def test_worker_request_bake_renders_and_stops_the_preview_timer(qapp: QApplication) -> None:
    """request_bake renders at full resolution in the worker and defers the preview."""
    worker = StudioWorker()
    worker.start()
    image = _gradient(16, 16)
    worker.set_source(image)
    spec = PipelineSpec(algorithm_id=None, palette=None)
    ready: list = []
    failed: list = []
    worker.bake_ready.connect(ready.append)
    worker.bake_failed.connect(failed.append)

    worker.request_preview(copy.deepcopy(spec))
    assert worker._debounce is not None and worker._debounce.isActive()
    worker.request_bake(copy.deepcopy(spec), StudioRenderContext())

    assert not worker._debounce.isActive(), "the preview timer must pause during a bake"
    assert not failed and len(ready) == 1
    assert np.array_equal(ready[0], render_studio_rgb8(image, spec, px_scale=1.0))


def test_worker_request_bake_without_a_source_fails_cleanly(qapp: QApplication) -> None:
    """A bake with no source emits bake_failed, never bake_ready."""
    worker = StudioWorker()
    worker.start()
    ready: list = []
    failed: list = []
    worker.bake_ready.connect(ready.append)
    worker.bake_failed.connect(failed.append)
    worker.request_bake(PipelineSpec(), StudioRenderContext())
    assert not ready and len(failed) == 1 and "Load an image" in failed[0]


def test_request_bake_is_asynchronous_and_commits_the_render(window: MainWindow) -> None:
    """request_bake renders off the GUI thread, locks the actions, then commits."""
    source = _gradient(24, 32)
    window.set_source(source)
    window.show_mode("dither")
    window._add_effect("noise")
    expected = window.render_current_full()
    assert expected is not None

    assert window.request_bake() is True
    assert window._baking is True
    assert not window.actions["bake_source"].isEnabled()
    assert not window.inspector.bake_button.isEnabled()
    assert window.request_bake() is False, "a bake already running must be refused"

    assert _wait_for(lambda: not window._baking), "the worker never answered the bake"
    QApplication.processEvents()
    assert window._baking is False
    assert window.actions["bake_source"].isEnabled()
    assert window.inspector.bake_button.isEnabled()
    assert window.current_mode() == "glitch"
    assert window.effect_stack.effect_ids() == []
    assert np.array_equal(
        window.source,
        np.ascontiguousarray(expected.astype(np.float32) / np.float32(255.0)),
    )


def test_request_bake_refuses_without_a_source(window: MainWindow) -> None:
    """No prepared source means no bake, and no wait state."""
    assert window.request_bake() is False
    assert window._baking is False
    assert window.actions["bake_source"].isEnabled() is False


def test_request_bake_emits_the_spec_and_the_render_context(window: MainWindow) -> None:
    """The bake request carries a spec snapshot and the mask/stream context."""
    window.set_source(_gradient())
    seen: list[tuple] = []
    window.bake_requested.connect(lambda spec, context: seen.append((spec, context)))

    assert window.request_bake() is True
    assert len(seen) == 1
    spec, context = seen[0]
    assert isinstance(spec, PipelineSpec) and spec is not window.spec
    assert isinstance(context, StudioRenderContext)
    assert _wait_for(lambda: not window._baking), "the bake never finished"


def test_on_bake_ready_commits_the_render_and_restores_the_ui(window: MainWindow) -> None:
    """_on_bake_ready commits exactly what the worker returned and lifts the wait state."""
    source = _gradient(24, 32)
    window.set_source(source)
    window.show_mode("dither")
    window._add_effect("channel_shift")
    rendered = window.render_current_full()
    assert rendered is not None

    window._baking = True
    QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
    window._on_bake_ready(rendered)

    assert window._baking is False
    assert QApplication.overrideCursor() is None
    assert window.current_mode() == "glitch"
    assert window.effect_stack.effect_ids() == []
    assert np.array_equal(
        window.source,
        np.ascontiguousarray(rendered.astype(np.float32) / np.float32(255.0)),
    )
    assert window.actions["bake_source"].isEnabled()
    assert window.inspector.bake_button.isEnabled()


def test_on_bake_failed_reports_and_reenables_the_bake_actions(
    window: MainWindow, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed bake reports the error, restores the cursor and re-enables the actions."""
    from lattice.i18n import tr

    window.set_source(_gradient())
    messages: list[str] = []
    monkeypatch.setattr(window, "report", lambda message: messages.append(message))
    window._baking = True
    window._update_bake_actions()
    QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
    assert not window.actions["bake_source"].isEnabled()
    assert not window.inspector.bake_button.isEnabled()

    window._on_bake_failed("boom")

    assert window._baking is False
    assert messages == [tr("Cannot bake: {error}", error="boom")]
    assert window.actions["bake_source"].isEnabled()
    assert window.inspector.bake_button.isEnabled()
    assert QApplication.overrideCursor() is None


def test_descreen_runs_even_when_no_grid_is_detected(window: MainWindow) -> None:
    """Removing print dots no longer depends on the grid confidence (Lot A fix)."""
    scan = _halftone()
    assert detect_grid(scan)[4] < MIN_GRID_CONFIDENCE
    assert not np.array_equal(descreen(scan), scan), "the test scan must show a screen"

    window.actions["descreen"].setChecked(True)
    window.set_source(scan)

    assert window.prepared_source is not None
    assert np.array_equal(
        window.prepared_source, np.ascontiguousarray(descreen(scan), dtype=np.float32)
    )


def test_prepare_and_descreen_both_apply_below_the_grid_confidence(
    window: MainWindow,
) -> None:
    """With prepare checked but a low confidence, the descreen pass still runs."""
    scan = _halftone()
    window.actions["prepare_source"].setChecked(True)
    window.actions["descreen"].setChecked(True)
    window.set_source(scan)

    assert window.prepared_source is not None
    assert np.array_equal(
        window.prepared_source, np.ascontiguousarray(descreen(scan), dtype=np.float32)
    )
    assert "No grid found" in window.grid_label.text()


def test_prepare_alone_leaves_a_low_confidence_image_untouched(window: MainWindow) -> None:
    """Without descreen, a below-confidence grid detection changes nothing."""
    scan = _halftone()
    window.actions["prepare_source"].setChecked(True)
    window.set_source(scan)
    assert window.prepared_source is not None
    assert np.array_equal(
        window.prepared_source, np.ascontiguousarray(scan, dtype=np.float32)
    )


def test_prepare_snaps_the_lattice_above_the_grid_confidence(window: MainWindow) -> None:
    """A confident lattice is still snapped when prepare is checked."""
    art = _pixel_art()
    cell_w, cell_h, offset_x, offset_y, confidence = detect_grid(art)
    assert confidence >= MIN_GRID_CONFIDENCE

    window.actions["prepare_source"].setChecked(True)
    window.set_source(art)

    snapped = snap_to_grid(art, (cell_w, cell_h, offset_x, offset_y))
    assert window.prepared_source is not None
    assert np.array_equal(
        window.prepared_source, np.ascontiguousarray(snapped, dtype=np.float32)
    )


def test_advanced_section_groups_the_source_fixes_with_a_title_and_hints(
    window: MainWindow,
) -> None:
    """The two source fixes sit under 'Fix source image', each with its own hint."""
    from PySide6.QtWidgets import QAbstractButton

    from lattice.i18n import tr

    section = window.inspector.sections["advanced"]
    subtitles = [
        widget for widget in section.body.findChildren(QLabel)
        if widget.objectName() == "advanced_subtitle"
    ]
    assert len(subtitles) == 1
    assert subtitles[0].text() == tr("Fix source image")
    hints = [
        widget for widget in section.body.findChildren(QLabel)
        if widget.objectName() == "advanced_hint"
    ]
    assert [hint.text() for hint in hints] == [
        tr("For pixel art that was upscaled or blurred"),
        tr("For scans of magazines, posters or comics"),
    ]
    assert window.actions["prepare_source"].text() == tr("Realign enlarged pixel art")
    assert window.actions["descreen"].text() == tr("Remove print dots")
    switches = {
        widget.objectName(): widget
        for widget in section.body.findChildren(QAbstractButton)
        if widget.objectName().startswith("switch_")
    }
    assert {"switch_prepare_source", "switch_descreen"} <= switches.keys()
    switches["switch_descreen"].setChecked(True)
    QApplication.processEvents()
    assert window.actions["descreen"].isChecked() is True
    switches["switch_descreen"].setChecked(False)
    QApplication.processEvents()
    assert window.actions["descreen"].isChecked() is False


def test_presets_and_saved_looks_never_touch_the_source_fix_switches(
    window: MainWindow, tmp_path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Loading a look keeps both switches as they are; saving never records them."""
    window.set_source(_gradient())
    window.actions["prepare_source"].setChecked(True)
    window.actions["descreen"].setChecked(True)

    preset = glyph_presets.SHIPPED_PRESET_DIR / "01_ascii_gameboy.json"
    assert window._load_preset_path(preset) is True
    assert window.actions["prepare_source"].isChecked() is True
    assert window.actions["descreen"].isChecked() is True

    target = tmp_path / "look.json"
    monkeypatch.setattr(window, "_ask_path", lambda *args, **kwargs: str(target))
    window.save_preset_dialog()
    saved = target.read_text(encoding="utf-8")
    assert "prepare_source" not in saved
    assert "descreen" not in saved


# --- 14. Review fixes: stale async bake, prepare revision, active look state --------


def test_a_stale_bake_result_is_ignored_and_never_overwrites_the_new_document(
    window: MainWindow,
) -> None:
    """A bake answering after the document changed is dropped: no image, no settings."""
    window.set_source(_gradient(24, 32))
    window.show_mode("dither")
    window._add_effect("noise")

    arrivals: list = []
    assert window.worker is not None
    window.worker.bake_ready.connect(lambda rendered: arrivals.append(rendered))

    assert window.request_bake() is True
    token = window._bake_token
    assert token is not None

    # The user loads another source while the bake runs in the worker thread.
    other = np.ascontiguousarray(np.clip(1.0 - _gradient(24, 32), 0.0, 1.0))
    window.set_source(other)
    new_source = window.source.copy()
    new_spec = copy.deepcopy(window.spec)
    new_mode = window.current_mode()

    stale = np.full((24, 32, 3), 7, dtype=np.uint8)
    window._on_bake_ready(stale)
    QApplication.processEvents()

    assert window._baking is False
    assert QApplication.overrideCursor() is None
    assert np.array_equal(window.source, new_source), "the stale bake overwrote the source"
    assert window.spec == new_spec, "the stale bake overwrote the settings"
    assert window.current_mode() == new_mode
    assert window.effect_stack.effect_ids() == ["noise"], "the stack was cleared by a stale bake"

    # The real worker answer arrives later: it is stale too and changes nothing.
    assert _wait_for(lambda: len(arrivals) >= 1), "the worker never answered the bake"
    QApplication.processEvents()
    assert np.array_equal(window.source, new_source)
    assert window.spec == new_spec
    assert window.current_mode() == new_mode


def test_a_bake_token_matching_the_document_still_commits(window: MainWindow) -> None:
    """A fresh result (same revision, spec and context) is committed as before."""
    source = _gradient(24, 32)
    window.set_source(source)
    window.show_mode("dither")
    window._add_effect("channel_shift")
    rendered = window.render_current_full()
    assert rendered is not None

    window._baking = True
    window._bake_token = window._current_bake_token()
    QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
    window._on_bake_ready(rendered)

    assert window._baking is False
    assert window._bake_token is None
    assert window.current_mode() == "glitch"
    assert np.array_equal(
        window.source,
        np.ascontiguousarray(rendered.astype(np.float32) / np.float32(255.0)),
    )


def test_on_bake_failed_relaunches_the_preview_when_a_source_is_loaded(
    window: MainWindow, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bake had cancelled the pending preview: a failure must ask for a new one."""
    from lattice.i18n import tr

    window.set_source(_gradient())
    previews: list[int] = []
    messages: list[str] = []
    monkeypatch.setattr(window, "_request_preview", lambda: previews.append(1))
    monkeypatch.setattr(window, "report", lambda message: messages.append(message))

    window._baking = True
    window._on_bake_failed("boom")
    assert window._baking is False
    assert window._bake_token is None
    assert previews == [1]
    assert messages == [tr("Cannot bake: {error}", error="boom")]

    window.set_source(None)
    previews.clear()
    window._baking = True
    window._on_bake_failed("boom again")
    assert previews == [], "no source loaded: no preview to relaunch"


def test_worker_bake_failure_message_has_no_doubled_prefix(qapp: QApplication) -> None:
    """studio_worker emits str(exc): the window adds the only "Cannot bake:" wrapper."""
    worker = StudioWorker()
    worker.start()
    failed: list[str] = []
    worker.bake_failed.connect(failed.append)
    worker.set_source(_gradient(8, 8))
    bad = PipelineSpec(
        algorithm_id="no_such_algorithm",
        palette=PaletteSpec(source="builtin", name="bw"),
    )
    worker.request_bake(bad, StudioRenderContext())
    assert len(failed) == 1
    assert "Bake failed" not in failed[0]
    assert "no_such_algorithm" in failed[0]


def test_prepare_toggle_bumps_the_source_revision(window: MainWindow) -> None:
    """Toggling a conditioning switch invalidates the drawer thumbnails at once."""
    window.set_source(_gradient())
    before = window._source_revision
    window._on_prepare_toggled(True)
    assert window._source_revision == before + 1
    QApplication.processEvents()
    assert window.looks_drawer._source_revision == window._source_revision


def test_bake_clears_the_active_look_and_undo_restores_it(window: MainWindow) -> None:
    """Bake lands on an unnamed picture: Custom look, no badge; undo brings the look back."""
    window.set_source(_gradient(24, 32))
    entry = next(item for item in window.looks_drawer.entries() if item.id == "pocket_green")
    window._apply_look_entry(entry)
    QApplication.processEvents()
    assert window._active_look_id == "pocket_green"

    assert window.bake_to_source() is True
    assert window._active_look_id is None
    assert not window.active_look_modified_badge.isVisible()
    assert window.active_look_label.text() == "Custom look"

    assert window.undo() is True
    QApplication.processEvents()
    assert window._active_look_id == "pocket_green"
    assert window.active_look_label.text() == "Pocket Green"
