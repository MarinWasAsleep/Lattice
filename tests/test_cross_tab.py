"""Workflow tests of the unified studio: mode switching, bake, undo and restore.

The old cross-tab suite proved that a rendered image could be sent from one window to
another. The studio removes the transfer entirely: there is one source and one effect
stack, so the claims to prove are different and stronger:

* changing the base mode keeps the source, the effects, the masks and the history;
* each base mode remembers its own algorithm, palette, renderer and style;
* Bake commits the full-resolution render into the source, and its undo restores the
  previous document (image included);
* Restore original brings back the file that was opened.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import copy

import numpy as np
import pytest
from PySide6.QtWidgets import QApplication

from lattice import color
from lattice.pipeline import EffectInstance
from lattice.ui.worker import PREVIEW_MAX_SIDE
from lattice.window import MODES, MainWindow

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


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


def _gradient(height: int = 48, width: int = 64) -> np.ndarray:
    """Return a deterministic float32 RGB gradient image in [0, 1]."""
    ys, xs = np.mgrid[0:height, 0:width].astype(np.float32)
    u = xs / max(1, width - 1)
    v = ys / max(1, height - 1)
    return np.ascontiguousarray(
        np.stack([0.15 + 0.7 * u, 0.15 + 0.7 * v, 0.85 - 0.6 * u * v], axis=2),
        dtype=np.float32,
    )


@pytest.mark.parametrize("mode", MODES)
def test_mode_switching_keeps_source_effects_and_masks(window: MainWindow, mode: str) -> None:
    """Every base mode keeps the one source, the one stack and the one seed."""
    source = _gradient()
    window.set_source(source)
    window.effect_stack.add("channel_shift", {"amount": 8.0})
    window.effects_expert.load(window.effect_stack, [])
    mask_id = window.mask_panel.new_mask()
    assert mask_id is not None
    window.effect_stack.set_mask(mask_id=mask_id, index=0)
    seed = window.controller.seed

    window.show_mode(mode)
    QApplication.processEvents()
    assert window.current_mode() == mode
    assert np.array_equal(window.source, source)
    assert window.effect_stack.effect_ids() == ["channel_shift"]
    assert window.effect_stack.mask_ids() == (mask_id,)
    assert window.controller.seed == seed
    assert window.mask_panel.mask_ids() == [mask_id]
    # The masked effect is part of the render in every mode.
    rendered = window.render_current_full()
    assert rendered is not None and rendered.shape == source.shape


def test_each_mode_remembers_its_own_base_look(window: MainWindow) -> None:
    """Dither keeps its algorithm/palette, Glyph its renderer/style, Raw stays continuous."""
    window.show_mode("dither")
    window._set_algorithm("bayer_4")
    window._set_palette("pico8")
    assert window.spec.algorithm_id == "bayer_4"
    assert window.spec.palette is not None and window.spec.palette.name == "pico8"

    window.show_mode("glyph")
    window._set_renderer("braille")
    assert window.spec.renderer == "braille"
    window.spec.renderer_style = {"threshold": 0.42}
    window._sync_all()

    window.show_mode("glitch")
    assert window.spec.algorithm_id is None and window.spec.palette is None

    window.show_mode("dither")
    assert window.spec.algorithm_id == "bayer_4"
    assert window.spec.palette is not None and window.spec.palette.name == "pico8"
    window.show_mode("glyph")
    assert window.spec.renderer == "braille"
    assert window.spec.renderer_style.get("threshold") == pytest.approx(0.42)


def test_bake_commits_the_full_resolution_render_and_clears_effects(window: MainWindow) -> None:
    """Bake stores the exact full-resolution render in the source and empties the stack."""
    source = _gradient(48, 64)
    window.set_source(source)
    window.effect_stack.add("noise", {"amount": 0.15})
    window.effects_expert.load(window.effect_stack, [])
    window.spec.brightness = 0.2
    window.spec.gamma = 1.4
    expected = window.render_current_full()
    assert expected is not None

    assert window.bake_to_source() is True
    expected_float = np.ascontiguousarray(
        expected.astype(np.float32) / np.float32(255.0), dtype=np.float32
    )
    assert window.source is not None
    assert np.array_equal(window.source, expected_float)
    assert window.effect_stack.effect_ids() == []
    assert window.spec.post_effects == []
    assert window.spec.brightness == 0.0
    assert window.spec.contrast == 0.0
    assert window.spec.gamma == 1.0
    assert window.spec.saturation == 0.0
    # The baked pixels are finished: the document lands in continuous Raw.
    assert window.current_mode() == "glitch"
    assert window.spec.algorithm_id is None and window.spec.palette is None
    assert np.array_equal(window.original_source, source)


def test_undo_of_bake_restores_the_previous_image_effects_and_mode(window: MainWindow) -> None:
    """Undo after Bake puts back the pre-bake source, effect stack and base mode."""
    source = _gradient(32, 40)
    window.set_source(source)
    window.show_mode("dither")
    window.effect_stack.add("channel_shift", {"amount": 8.0})
    window.effects_expert.load(window.effect_stack, [])
    seed = window.controller.seed

    assert window.bake_to_source() is True
    assert np.array_equal(window.source, source) is False

    assert window.undo() is True
    assert window.current_mode() == "dither"
    assert np.array_equal(window.source, source)
    assert window.effect_stack.effect_ids() == ["channel_shift"]
    assert window.controller.seed == seed

    assert window.redo() is True
    assert window.current_mode() == "glitch"
    assert window.effect_stack.effect_ids() == []


def test_bake_resets_pre_processing_so_it_is_not_applied_twice(window: MainWindow) -> None:
    """Pre-effects, pre-blur and auto-levels are already in the baked pixels: drop them."""
    source = _gradient(32, 40)
    window.set_source(source)
    window.spec.pre_effects = [EffectInstance("noise", {"amount": 0.3})]
    window.spec.pre_blur = 1.5
    window.spec.auto_levels = True
    assert window.bake_to_source() is True

    assert window.spec.pre_effects == []
    assert window.spec.pre_blur == 0.0
    assert window.spec.auto_levels is False
    # The baked source is the finished picture: a continuous render returns it unchanged.
    assert np.array_equal(window.render_current_full(), color.to_rgb8(window.source))


def test_restore_original_brings_back_the_opened_file(window: MainWindow, tmp_path) -> None:
    """Restore original returns the source to the file opened before any Bake."""
    source = _gradient(24, 32)
    path = tmp_path / "original.png"
    color.to_pil(color.to_rgb8(source)).save(path, format="PNG")
    assert window.open_path(path) is True
    opened = window.source.copy()

    window.effect_stack.add("scanlines", {})
    window.effects_expert.load(window.effect_stack, [])
    assert window.bake_to_source() is True
    assert not np.array_equal(window.source, opened)
    assert window.restore_original_source() is True
    assert np.array_equal(window.source, opened)
    assert path.read_bytes(), "the source file must still exist"


def test_bake_uses_full_resolution_not_the_preview_proxy(window: MainWindow) -> None:
    """A source wider than PREVIEW_MAX_SIDE is baked at its real size."""
    height, width = 64, PREVIEW_MAX_SIDE + 176
    source = _gradient(height, width)
    window.set_source(source)
    assert window.bake_to_source() is True
    assert window.source is not None
    assert window.source.shape == (height, width, 3)


def test_receive_image_rejects_invalid_shapes_and_sanitises_nan(window: MainWindow) -> None:
    """Invalid shapes are refused; NaN and out-of-range floats are sanitised."""
    for bad in (
        np.zeros((16, 16), dtype=np.float32),
        np.zeros((16, 16, 4), dtype=np.uint8),
        np.zeros((0, 16, 3), dtype=np.uint8),
    ):
        assert window.receive_image(bad) is False
        assert window.source is None
        assert window.statusBar().currentMessage()

    dirty = np.array(
        [[[np.nan, np.inf, -np.inf], [-0.5, 0.25, 2.5]]],
        dtype=np.float32,
    )
    assert window.receive_image(dirty, source_label="Test") is True
    assert window.source is not None
    assert np.isfinite(window.source).all()
    assert np.allclose(
        window.source,
        np.array([[[0.0, 1.0, 0.0], [0.0, 0.25, 1.0]]], dtype=np.float32),
    )


def test_snapshots_restore_spec_stack_and_mode(window: MainWindow) -> None:
    """A snapshot taken in Dither restores its spec, effect stack and base mode."""
    window.set_source(_gradient(24, 32))
    window.show_mode("dither")
    window._set_algorithm("bayer_8")
    window.effect_stack.add("noise", {"amount": 0.1})
    window.effects_expert.load(window.effect_stack, [])
    spec_before = copy.deepcopy(window.spec)
    ids_before = list(window.effect_stack.effect_ids())
    snap = window.take_snapshot("Dither base")

    window.show_mode("glyph")
    window._set_renderer("quadrant")
    assert window.restore_snapshot(snap.id) is True
    assert window.current_mode() == "dither"
    assert window.spec.algorithm_id == "bayer_8"
    assert window.effect_stack.effect_ids() == ids_before
    assert window.spec.palette == spec_before.palette
