"""Tests for the shared renderer option table of ``lattice.renderers.options``.

The table is what every mode's renderer panel shows and what a preset stores (D5), so these
tests pin its coverage of the registered renderers and its Qt-free import rather than any
widget behaviour. Vague 1, task 1.1.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from lattice.cell import list_renderers
from lattice.renderers.options import clean, defaults_for, specs_for

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_every_registered_renderer_is_covered() -> None:
    for name in list_renderers():
        specs = specs_for(name)
        assert isinstance(specs, tuple), name
        declared = {spec.key: spec.default for spec in specs}
        defaults = defaults_for(name)
        assert set(defaults) <= set(declared), name
        for key, value in defaults.items():
            assert value == declared[key], (name, key)


def test_defaults_clean_to_an_empty_style() -> None:
    for name in list_renderers():
        assert clean(name, defaults_for(name)) == {}, name


def test_unknown_renderer_has_no_option() -> None:
    assert specs_for("nope") == ()
    assert defaults_for("nope") == {}


def test_importing_the_table_does_not_load_qt() -> None:
    code = 'import lattice.renderers.options, sys; print("PySide6" in sys.modules)'
    done = subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert done.stdout.strip() == "False", done.stderr


# --- the Script Slayer / Edge-aware additions -----------------------------------


def _specs(renderer: str) -> dict:
    """Return the option table of renderer, keyed by option name."""
    return {spec.key: spec for spec in specs_for(renderer)}


def test_glyph_ramp_declares_the_script_slayer_options() -> None:
    """inject, brightness_matched, edges and edge_threshold are offered, off by default."""
    specs = _specs("glyph_ramp")
    assert {"inject", "brightness_matched", "edges", "edge_threshold"} <= set(specs)
    assert (specs["inject"].kind, specs["inject"].default) == ("text", "")
    assert specs["inject"].nullable is True
    assert (specs["brightness_matched"].kind, specs["brightness_matched"].default) == (
        "bool", False)
    assert (specs["edges"].kind, specs["edges"].default) == ("bool", False)
    threshold = specs["edge_threshold"]
    assert (threshold.kind, threshold.default) == ("float", 0.25)
    assert (threshold.minimum, threshold.maximum) == (0.05, 0.95)


def test_bitmask_and_shape_declare_mode_and_invert() -> None:
    """Every bitmask geometry and glyph_shape gain the same two options."""
    for renderer in ("braille", "sextant", "quadrant", "half_block", "glyph_shape"):
        specs = _specs(renderer)
        assert specs["mode"].kind == "choice", renderer
        assert specs["mode"].default == "mono", renderer
        assert specs["mode"].choices == ("mono", "fg_colour"), renderer
        assert (specs["invert"].kind, specs["invert"].default) == ("bool", False), renderer


def test_the_new_options_clean_away_at_their_defaults() -> None:
    """A preset written before these options existed stays minimal and renders the same."""
    for renderer in ("glyph_ramp", "braille", "sextant", "quadrant", "half_block",
                     "glyph_shape"):
        declared = {spec.key: spec.default for spec in specs_for(renderer)}
        values = {key: value for key, value in declared.items() if key in {
            "inject", "brightness_matched", "edges", "edge_threshold", "mode", "invert"}}
        assert clean(renderer, values) == {}, renderer


def test_edge_threshold_is_a_float_option_with_bounded_steps() -> None:
    """The panel gets a real slider range, not an unbounded spin box."""
    spec = _specs("glyph_ramp")["edge_threshold"]
    assert spec.step == 0.05
    assert 0.0 < float(spec.minimum) < float(spec.maximum) <= 1.0
