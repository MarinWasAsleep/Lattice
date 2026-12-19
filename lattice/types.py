"""Core type aliases and parameter specifications."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import numpy as np

Image = np.ndarray
Indices = np.ndarray
Palette = np.ndarray
RGB8 = np.ndarray
# Straight-alpha RGBA: float32 (H, W, 4) in [0, 1] for working images, uint8 (H, W, 4) for I/O.
ImageRGBA = np.ndarray
RGBA8 = np.ndarray


@dataclass(frozen=True)
class ParamSpec:
    """Description of one user-facing parameter of an algorithm or an effect."""

    id: str
    label: str
    kind: Literal["float", "int", "bool", "choice"]
    default: float | int | bool | str
    min: float | None = None
    max: float | None = None
    step: float | None = None
    choices: tuple[str, ...] = ()
    # A choice may hold several names joined by "+" ("rotate+scale"). The registry cannot
    # know that a given effect reads them that way, so the effect declares it instead of
    # the registry guessing: without this flag a documented composition is unreachable
    # from a preset ("invalid choice for 'transform': 'rotate+scale'").
    composable: bool = False
    # "px": a size in pixels of the full-resolution image. The pipeline multiplies it by the
    # preview scale, so a downscaled preview shows the same look as the full export.
    unit: str = ""
    # Conditions on sibling params, all required for this one to change the image:
    # ((param_id, op, value), ...) with op in ==, !=, >, >=, <, <=, in, not in.
    # The inspector hides the control while one fails; presets are unaffected.
    active_when: tuple[tuple[str, str, object], ...] = ()
