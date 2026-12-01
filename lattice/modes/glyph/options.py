"""Compatibility re-export of the shared renderer option table.

The table itself now lives in ``lattice.renderers.options`` because Glyph, Dither and Glitch
all need it (D5). This module keeps the old import path working for the Glyph callers without
defining anything of its own.
"""

from __future__ import annotations

from lattice.renderers.options import (
    OPTIONS,
    OptionSpec,
    clean,
    defaults_for,
    invalid_hint,
    specs_for,
    valid,
)

__all__ = ["OptionSpec", "OPTIONS", "clean", "defaults_for", "invalid_hint", "specs_for",
           "valid"]
