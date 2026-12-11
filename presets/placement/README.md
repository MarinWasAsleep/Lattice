# Placement presets

Five presets that put the trame somewhere other than a square grid. They are the visible half of
`lattice/placement.py` and of the `placed` renderer: the geometry decides **where** a mark goes, the
already-dithered cell decides **what colour** it is.

| File | Placement | Palette | What it shows |
|---|---|---|---|
| `dither_10_spiral_pico8.json` | `spiral` | PICO-8 | An Archimedean spiral: dense at the centre, open at the rim, no concentric ring visible |
| `dither_11_brick_gameboy.json` | `brick` | Game Boy | A running bond: every other row shifted by half a mark, the classic offset grid |
| `dither_12_weave_ega.json` | `weave` | EGA | A square lattice whose marks turn by multiples of 90°, alternating direction by row and column |
| `dither_13_phyllotaxis_cga0.json` | `phyllotaxis` | CGA 0 (high) | The sunflower: 137.507764° per step, radius shrinking by 1/1.01, so no two marks align |
| `dither_14_path_grey8.json` | `path` | Grey 8 | Marks laid along the ridge of the image's own ink, with the spacing solved so the last one lands on the end |

Render one:

```bash
.venv/bin/python -m lattice dither render \
  --preset presets/placement/dither_10_spiral_pico8.json \
  --in tests/data/baseline/source.png --out spiral.png
```

This folder is **separate from `presets/starter/`**, which stays at twelve presets, four per mode:
those are the reference set the tests and the README describe, and adding to them would make both
statements false.

Each preset carries its settings in `renderer.style`, so it needs no new field in the preset format
(decision D3 in `docs/grill/2026-12-01-lattice-mecaniques.md`). Use the window's Renderer panel — or
edit the JSON — to change the placement, the mark shape, the ring offset or the spacing.
