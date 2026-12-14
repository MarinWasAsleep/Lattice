"""Capture the render digest baseline: one sha256 per (renderer, placement, palette).

The digests pin what a render *looks like* without committing an image, so a change in a
renderer, a geometry or a palette shows up as a named key instead of as a silent pixel drift
(decision D6 of `docs/grill/2026-12-01-lattice-mecaniques.md`).

Two families of case are captured:

* the presets of `presets/placement/` and `presets/stroke/`, rendered through the real preset
  reader, so the file follows the presets rather than a private description of them;
* every renderer registered in the core, rendered at its declared defaults through one fixed
  dither spec, so a newly registered renderer cannot land without a digest.

The tool never overwrites without `--write`, and it exits non-zero when the file differs from a
fresh capture, which makes it usable as a gate by hand:

    .venv/bin/python tools/capture_render_baseline.py            # report drift, exit 1
    .venv/bin/python tools/capture_render_baseline.py --write    # accept the new digests
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import lattice.dither  # noqa: E402, F401  (registers every algorithm)
import lattice.effects  # noqa: E402, F401  (registers every effect)
import lattice.renderers  # noqa: E402, F401  (registers every renderer)
from lattice import color  # noqa: E402
from lattice.cell import list_renderers  # noqa: E402
from lattice.pipeline import PaletteSpec, PipelineSpec, render  # noqa: E402
from lattice.preset import load_preset, to_pipeline_spec  # noqa: E402
from lattice.types import RGB8  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "tests" / "data" / "render_baseline.json"
SOURCE = ROOT / "tests" / "data" / "baseline" / "source.png"
PRESET_DIRS = (ROOT / "presets" / "placement", ROOT / "presets" / "stroke")
EMPTY = "-"
# A byte digest is only honest for a render whose colours come straight from the palette. A shaded
# render (the banded tube) draws float factors through the platform's libm and its rasteriser, and
# two CI runners agreed with each other on a value this machine never produced: bit-identity was
# never true there, it was only untested. Those renderers are covered by numeric assertions in
# their own test file, which are machine-independent by construction.
SHADED_RENDERERS: frozenset[str] = frozenset({"stroke"})
FIXED_PIXEL_SIZE = 2
FIXED_ALGORITHM = "threshold"
FIXED_PALETTE = "grey_8"


def source_image() -> np.ndarray:
    """Return the committed reference photo as a float32 image."""
    return color.to_float(Image.open(SOURCE))


QUANTUM = 4


def digest(frame: RGB8) -> str:
    """Return the sha256 hex of a frame quantised to QUANTUM levels per channel, out of 255.

    A byte-exact hash of a shaded render is a statement about the platform's libm, not about the
    picture: ``sin`` and ``pow`` differ in the last bit between glibc builds, so a one-level
    rounding flip changed a digest on CI while the image was unchanged. Quantising to 4/255 keeps
    every visible difference (a palette step is 255) and drops the last-bit noise. Two of the
    renderers here are palette-exact and would hash identically either way; the banded tube is not.
    """
    data = np.ascontiguousarray(frame, np.uint8).astype(np.int16)
    quantised = np.clip((data + QUANTUM // 2) // QUANTUM * QUANTUM, 0, 255).astype(np.uint8)
    return hashlib.sha256(quantised.tobytes()).hexdigest()


def _key(renderer: str, placement: str, palette: str) -> str:
    """Return the three-field key of one case."""
    return "|".join((renderer or EMPTY, placement or EMPTY, palette or EMPTY))


def _renderer_case(name: str, source: np.ndarray) -> tuple[str, str]:
    """Return the key and digest of one renderer rendered at its declared defaults."""
    spec = PipelineSpec(
        algorithm_id=FIXED_ALGORITHM,
        palette=PaletteSpec(source="builtin", name=FIXED_PALETTE),
        pixel_size=FIXED_PIXEL_SIZE,
        renderer=name,
        renderer_style={},
    )
    return _key(name, EMPTY, FIXED_PALETTE), digest(render(source, spec))


def _preset_case(path: Path, source: np.ndarray) -> tuple[str, str]:
    """Return the key and digest of one placement preset rendered through the preset reader."""
    preset = load_preset(path)
    spec = to_pipeline_spec(preset)
    placement = str(spec.renderer_style.get("placement", EMPTY))
    palette = spec.palette.name if spec.palette is not None else EMPTY
    return _key(spec.renderer, placement, palette), digest(render(source, spec))


def preset_paths() -> list[Path]:
    """Return every captured preset, sorted, so a capture is reproducible.

    A preset's key is `<renderer>|<placement>|<palette>`, and a renderer without a `placement`
    option contributes `-`: a preset of such a renderer must therefore not use the palette of
    the fixed renderer case below, or its digest would replace that one instead of adding to it
    (`presets/stroke/README.md` says which palettes those are).
    """
    return sorted(
        path for directory in PRESET_DIRS if directory.is_dir()
        for path in directory.glob("*.json")
    )


def capture() -> dict[str, str]:
    """Return every digest of the baseline, keyed by renderer, placement and palette."""
    source = source_image()
    digests: dict[str, str] = {}
    for path in preset_paths():
        key, value = _preset_case(path, source)
        if key.split("|")[0] in SHADED_RENDERERS:
            print(f"skipped  {key} (shaded: covered by its own numeric assertions)")
            continue
        digests[key] = value
    for name in list_renderers():
        if name in SHADED_RENDERERS:
            continue
        key, value = _renderer_case(name, source)
        digests[key] = value
    return dict(sorted(digests.items()))


def load() -> dict[str, str]:
    """Return the committed baseline, or an empty mapping when it does not exist yet."""
    if not BASELINE.is_file():
        return {}
    return json.loads(BASELINE.read_text(encoding="utf-8"))


def changes(old: dict[str, str], new: dict[str, str]) -> tuple[list[str], list[str], list[str]]:
    """Return the added, changed and removed keys between two baselines."""
    added = sorted(set(new) - set(old))
    removed = sorted(set(old) - set(new))
    changed = sorted(key for key in set(old) & set(new) if old[key] != new[key])
    return added, changed, removed


def main(argv: list[str] | None = None) -> int:
    """Report or write the baseline; exit 1 when it drifts and --write is absent."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--write", action="store_true", help="accept the captured digests")
    args = parser.parse_args(argv)

    new = capture()
    old = load()
    added, changed, removed = changes(old, new)
    for label, keys in (("added", added), ("changed", changed), ("removed", removed)):
        for key in keys:
            print(f"{label:8} {key}")
    if not (added or changed or removed):
        print(f"unchanged: {len(new)} digests")
        return 0
    if not args.write:
        print("baseline drifted: re-run with --write and say why in the commit", file=sys.stderr)
        return 1
    BASELINE.parent.mkdir(parents=True, exist_ok=True)
    BASELINE.write_text(json.dumps(new, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote {BASELINE.relative_to(ROOT)}: {len(new)} digests")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
