# Curated looks

Twenty-five signature presets (`presets/looks/01..25`), indexed alongside 14 classic library presets in `index.json` (39 curated looks total across 5 families). Each one is a finished look rather than a technique demo: put a photo in,
get a poster out. They are version 3 presets, so every Lattice app opens them, and they use no
field the format does not already have.

| File | App / renderer | Palette | What it does |
|---|---|---|---|
| `01_script_slayer_crimson` | glyph · `glyph_ramp` | crimson `#8B0000` → vermilion `#E63946` → gold `#FFA300` → ivory `#FFF1E8` | A `recolor` pre-effect pushes every photo onto a fire ramp, then 8 px glyphs take their cell colour on a `#0B0B0C` canvas. `edges` snaps contours to `- / \| \`, `brightness_matched` picks the glyph, a warm bloom and a 2 px chromatic fringe finish it |
| `02_script_slayer_acid` | glyph · `glyph_ramp` | emerald `#008751` → acid `#7CFF3A` → `#E0FFE8` | The same recipe with a dense ASCII ramp (`MW80#=+:-. `), so the cells fill cleanly in any monospace font: a terminal ghost with a neon bloom and fine scanlines |
| `03_braille_midnight` | glyph · `braille` | midnight blue → cyan `#29ADFF` → signal red `#C50708` → off-white | Braille cells lit as colour with `invert` on a dark canvas. The blues carry the landscape; the red is the punctum and only lands on the warm rock |
| `04_pixelsort_diagonal` | glitch · `pixel` | none (continuous) | Continuous mode, contrast +0.15, then a 35° pixel sort through the 0.05 to 0.90 luma band, a chromatic fringe and film grain |
| `05_photocopie_grain` | dither · `pixel` | lifted charcoal `#16181C` + warm paper `#F2EFEA` | Atkinson at 2 px with a harder contrast: a 1-bit xerox that keeps its toner grain |
| `06_accent_rouge_riso` | dither · `pixel` | ink `#141117`, signal red `#D7242B`, paper `#F4F1EA` | Two inks ordered by Bayer 8, so the red survives as a small, deliberate accent instead of a wash |
| `07_thermique_ghost` | glitch · `pixel` | none (continuous) | A thermal LUT applied in `post_effects` (cobalt `#1B1F3B` → cyan `#29ADFF` → amber `#FFA300` → vermilion `#E63946`) with halation and sensor grain |
| `08_erode_seuil_dur` | dither · `pixel` | ink `#141117`, paper `#F6F5F0` | A hard luminance threshold at 1 px: the bright half of the frame is erased to paper, the rest holds as ink shapes, sharpened and barely grained |
| `09_vhs_nocturne` | glitch · `pixel` | none (continuous) | A quiet tape: NTSC chroma bleed and head switching, curved phosphor scanlines with an aperture grille, and a cool RGB shift |
| `10_plotter_gravure` | dither · `plotter` | ink `#16181C`, signal red `#C50708` | Ostromoukhov quantised to two inks, then drawn as 45° hatching (spacing 6, line width 2) on `#F4EFE6` paper: shadows cut in black, light cut in red |
| `11_ascii_midnight` | glyph · `glyph_ramp` | midnight_signal, shared with the braille look: `#0B0B0C` → night blue → cyan `#29ADFF` → signal red `#C50708` → off-white | The ASCII ramp (`@%#*+=-:. `) in `fg_colour` on a dark canvas, with `brightness_matched`, `edges` at 0.28 and a very light bloom plus a 1 px chromatic fringe |
| `12_vector_storm` | dither · `plotter` (`flow_field`) | `#06040D` → violet → pink → cyan | Arcade vector monitor: flow-field traces glowing on pitch black with bloom and fine scanlines |
| `13_marquee_bulbs` | dither · `placed` (`weave`, `circle`) | `#080808`, red, green, amber, warm white | Tricolour LED scoreboard with Stucki quantisation, soft bloom and subtle CRT vignette |
| `14_ghost_sprite` | dither · `pixel` | breadbin dusk (indigo, teal, olive) | Pre-effect echo + posterize into Bayer 2 pixels and scanlines |
| `15_cctv_loop` | dither · `pixel` | cold surveillance grey-green | Horizontal line dither, monochrome grain, LP NTSC noise and heavy curved CRT vignette |
| `16_night_vision` | glyph · `half_block` | dark emerald phosphor | Bayer 4 + emerald half-blocks dubbed over EP NTSC noise and scanlines |
| `17_negative_reel` | dither · `pixel` | deep indigo → cyan → cream | Inverted recolor + dot diffusion + horizontal RGB shift + telecine NTSC/CRT |
| `18_signal_tunnel` | glitch · `pixel` | none (continuous) | Scale feedback tunnel quantized by discrete synth recolor, NTSC bleed and CRT shadow mask |
| `19_newsprint_cmyk` | glitch · `pixel` | none (continuous) | Four-ink offset press (`halftone_cmyk` 42 lpi with ink colours) + paper grain |
| `20_yellow_zine` | dither · `pixel` | charcoal `#141117`, signal red `#C50708`, cadmium yellow `#F4D11B` | Street fanzine on yellow stock: Bayer 4 dither + red midtone punch + toner dust |
| `21_flow_etching` | dither · `plotter` (`flow_field`) | Prussian blue `#142130` / `#356899` on cream `#EDE3D2` | Organic topographic ink currents over aged paper |
| `22_amber_telemetry` | glyph · `glyph_ramp` | amber phosphor on `#0B0B0C` | Three-stage hybrid (Bayer 8 + edge-aware ASCII + scanlines + warm bloom) |
| `23_cobalt_wire` | glyph · `sextant` | cobalt blue + signal red `#D7242B` on `#F2F5F8` | Light-paper technical blueprint in Atkinson-dithered sextant blocks + subtle RGB fringe |
| `24_concrete_drift` | dither · `pixel` | charcoal, concrete, rust `#C53A1F`, paper | Brutalist digital erosion: displaced blocks + Bayer 4 + subtle byte drift |
| `25_prism_fracture` | dither · `placed` (`brick`, `square`) | `#0B0B0C`, slate, cyan `#29ADFF`, fire orange `#FF6B35` | Brick mosaic fractured by a steep 125° diagonal pixel sort and chromatic fringe |

## How the palette rule is kept

Each look is a paper or charcoal field plus **one** accent hue, as in the reference atlas: the
crimson and acid Script Slayer looks are monochrome plus a hot family, the riso look is literally
two inks, and the thermal look earns its spectrum because a LUT is the subject. Where a look
declares a custom palette, the colours sit in the preset itself (`palette.source: "custom"`), so
the file is self-contained; the continuous looks declare `palette: null` and `algorithm: null`,
which is what the pipeline requires to skip quantisation.

The `recolor` ramps use colours from the effect's own registered menu, which caps a custom ramp at
four stops: `#0B0B0C` and `#7CFF3A` are not offered there, so the nearest registered inks stand in
(`#140C1C`, `#00E436`) and the exact tones live in the *palette* instead, which accepts any
`#rrggbb`.

## Render one

```bash
.venv/bin/python -m lattice glyph render \
  --preset presets/looks/01_script_slayer_crimson.json \
  --in docs/00-source.jpg --out script-slayer.png

.venv/bin/python -m lattice dither render \
  --preset presets/looks/10_plotter_gravure.json \
  --in docs/00-source.jpg --out gravure.png
```

Every look was tuned against `docs/00-source.jpg`, which holds a smooth sky, hard rock, fine
texture and a dark water mass, so a mapping that clips the sky or loses the water shows at once.
`tests/test_curated_looks.py` renders all eleven on that photo (at 160 px) and on a synthetic image,
and asserts each one loads through both readers, renders without a fallback, spreads its colours,
and moves measurably away from its input.

```bash
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_curated_looks.py
```
