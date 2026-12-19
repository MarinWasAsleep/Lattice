# Stroke presets

Two presets that fill a ribbon with concentric bands instead of dithering a grid. They are the
visible half of `lattice/stroke.py` and of the `stroke` renderer: `lattice/stroke.py` decides
**how** the ribbon is shaped and shaded (the width profile, the dash and dot profiles, the band
ramp of §A.8), the ink of the source decides **where** it runs — the ridge of the image, traced
exactly as the `placed` renderer's `path` placement traces it.

| File | What it strokes | Bands | What it shows |
|---|---|---|---|
| `dither_15_tube_gameboy.json` | The ink's ridge, 48 px wide | 16 | The pipe: 16 concentric bands across the ribbon, lit from 110°, dark along one edge and bright near the other, with the specular off centre rather than in the middle |
| `dither_16_line_amber_pico8.json` | The ink's ridge, 12 px wide | 6 | The decorative line: a wave dash (`line_type` 2) with a lens taper at both ends (`dot_type` 3), six plain cylinder bands (`colour_type` cylinder, `light_effect` off) in amber |

Render one:

```bash
.venv/bin/python -m lattice dither render \
  --preset presets/stroke/dither_15_tube_gameboy.json \
  --in tests/data/baseline/source.png --out tube.png
```

Both presets carry their settings in `renderer.style`, so they need no new field in the preset
format (decision D3 in `docs/grill/2026-12-01-lattice-mecaniques.md`). Neither declares a `seed`
that the renderer reads: `stroke` draws a pure function of the grid and its options, and its `seed`
is there because the preset format carries one.

The palettes are `gameboy` and `pico8` on purpose. `tools/capture_render_baseline.py` keys a digest
by `<renderer>|<placement>|<palette>`, and a `stroke` preset has no `placement` option, so its key
reads `stroke|-|<palette>` — the same shape as the renderer's own default case, which is captured
with `grey_8`. A stroke preset on `grey_8` would therefore overwrite that digest instead of adding
its own, so no preset here uses it.

This folder is separate from `presets/placement/`, from `presets/effects/` and from
`presets/starter/`: `starter` stays at twelve presets, four per mode, and adding to it would make
the tests and the README describe something false.

To explore, use the window's Renderer panel — or edit the JSON. `bands` (2 to 100) sets how many
concentric slabs fill the ribbon, `width` its half-width in pixels, `light_direction` (degrees)
which edge catches the light, and `base_colour` the single colour every band multiplies: a
`stroke` never draws a palette colour, so the palette only decides the ink its ridge follows.
