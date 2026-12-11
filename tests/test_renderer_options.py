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
