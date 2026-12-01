![Lattice, Dither tab: a gallery of algorithms on the left, the dithered photo in the centre, settings on the right](docs/01-dither.png)

# Lattice

Lattice turns a photo into dithered pixel art, text, or glitched signal. It has three modes —
Dither, Glyph, Glitch — in one window with three tabs, and a command line so the same presets
can run in a script.

It is built for making things: pixel art, riso prints, GIFs, generative art, album covers.
The interface is dark and the image sits in the middle.

## Before / after

| Source | Dither | Glyph | Glitch |
|:---:|:---:|:---:|:---:|
| ![Source photo of a fjord](docs/00-source.jpg) | ![Ordered dithering, PICO-8 palette](docs/04-render-dither.png) | ![Quadrant blocks, PICO-8 palette](docs/05-render-glyph.png) | ![VHS soft](docs/06-render-glitch.png) |
| Original photo | Ordered dither, PICO-8 palette | Quadrant blocks, PICO-8 palette | VHS soft |

## The three modes

### Dither

![Dither tab](docs/01-dither.png)

More than 40 dithering algorithms, with a searchable gallery that previews each one. Error
diffusion (Floyd-Steinberg, Atkinson, Stucki, Sierra and others), ordered dithering (Bayer from
2×2 to 16×16, blue noise, cluster dot) and halftone (dots, lines, squares) are all there.

Built-in palettes: Game Boy, PICO-8, EGA, CGA, greys, CMYK, RGB — plus palette extraction from
the image itself. Pixel size, brightness, contrast, gamma and saturation are adjustable, and the
preview updates as you change them.

### Glyph

![Glyph tab](docs/02-glyph.png)

Redraws the image with glyphs: ASCII, Braille, quadrant blocks or solid shapes. In ASCII mode
you set the character ramp yourself and pick the foreground and background colours. The result
can be exported as an image or as plain text.

### Glitch

![Glitch tab](docs/03-glitch.png)

Signal degradation, built as a stack of effects you add, reorder, toggle and remove:

- CRT: curvature, phosphor mask, sweep, scanlines
- Feedback
- Displacement
- Pixel sorting
- VHS / NTSC
- Byte corruption ("byte mosh")
- Echo: fading ghosts of the frame, each one fainter than the last and pushed one step further out
- Tile mirror: the frame's first tile folded and repeated seamlessly over the whole frame
- Wipe: a soft front sweeping across the frame and fading everything behind it to one colour
- Cell displacement: the frame quantised into a `cells × cells` grid and shifted by each cell's
  own mean, so it breaks into blocks

A wipe is a directional **fade**, not a reveal: an effect in a chain is handed the frame as the
earlier effects left it, with nothing behind it, so it can only paint toward a colour — it can
never bring back a previous state.

Any effect can be limited to a mask, and the seed can be re-rolled to get a different result
from the same settings. Loops can be rendered as GIF or APNG, and any numeric effect parameter
can carry one — see [Loops](#loops).

## Renderers

Every mode draws through a shared set of renderers: `pixel`, the glyph families (Braille, half
block, quadrant, sextant, glyph ramp, glyph shapes, text) and the two the mechanics lot added,
`placed` and `stroke`. The renderer decides *how* a cell is drawn; the mode's dither and palette
decide what colour it is.

### Placement: `placed`

`placed` dithers nothing. It takes the already-quantised cell grid and puts one mark per instance
of a geometry, so the trame stops being a square grid while the colours stay the palette's. Five
geometries:

| Placement | What it draws |
|---|---|
| `spiral` | An Archimedean spiral — one turn adds one pattern height — dense at the centre and open at the rim |
| `brick` | A running bond: each row slides by a percentage of the pattern width, so the classic offset grid |
| `weave` | A square lattice whose marks turn by multiples of 90°, alternating direction by row and column, so neighbours cross instead of meeting at a right angle |
| `phyllotaxis` | The sunflower: 137.507764° per step with the radius shrinking by a factor 1.01, so no two marks line up |
| `path` | Marks laid along the ridge of the image's own ink, turned onto the path's normal, spaced so the last one lands on the end |

Two limits are real: the path is the per-row brightest cell, so a flat image gives a straight
line, and an instance whose whole box would leave the canvas is dropped rather than clamped.

### Stroke: `stroke`

`stroke` traces one polyline down that same ink ridge and covers it with a ribbon of `bands`
concentric slabs, each shaded like a lit cylinder: dark along one edge, bright near the other,
the specular flash off centre rather than in the middle. A flat line of one colour has no
cross-section and no direction of light — turning a segment changes nothing about it. The bands
carry both, and the highlight follows the direction of the segment it wraps. The output holds one
colour, `base_colour`, multiplied by each band's factor, so the palette only decides the ink the
ridge follows.

### The Renderer panel

The panel that picks the renderer and edits its options is in all three windows: a tab in Dither,
a tab in Glyph, and a dock on the right in Glitch. It is one widget —
`lattice/ui/renderer_panel.py`, which used to be a Glyph-only module — and it lists every
registered renderer with that renderer's own option rows. A preset that names no renderer still
reloads as `pixel`.

## Install

### Option 1: download a binary

Go to the [Releases page](../../releases) and download the files for your system:

| System | Window | Command line |
|---|---|---|
| Linux | `Lattice` | `lattice-cli` |
| Windows | `Lattice.exe` | `lattice-cli.exe` |

No Python installation is needed for these. On Linux, make them executable first:

```bash
chmod +x Lattice lattice-cli
```

### Option 2: from source

You need Python 3.13 or newer. The core depends on numpy, numba and Pillow; the interface uses
PySide6.

```bash
pip install -e ".[ui]"
```

Then:

```bash
lattice                  # opens the window
lattice <mode> <verb>    # command line
```

## Command line

The command line takes the same presets as the window. Each command reads an image and writes a
result:

```bash
# Dither: Game Boy palette, Bayer 8×8
lattice dither render --preset presets/starter/dither_01_gameboy_bayer8.json --in photo.jpg --out out.png

# Glyph: quadrant blocks, PICO-8 palette
lattice glyph render --preset presets/starter/glyph_03_quadrant_pico8.json --in photo.jpg --out out.png

# Glitch: soft VHS
lattice glitch render --preset presets/starter/glitch_01_vhs_soft.json --in photo.jpg --out out.png

# Glitch: an 8-frame looping GIF
lattice glitch loop --preset presets/starter/glitch_01_vhs_soft.json --in photo.jpg --out loop.gif --frames 8
```

## Loops

`loop` renders N frames while one thing varies and writes a GIF or an APNG. What varies is an
*axis*: `seed`, `offset`, `iterations` or `param`. `param` walks any numeric effect parameter
from A to B and back — written `<effect>.<key>` — which is how the mechanics animate without a
new axis for each of them:

```bash
lattice glitch loop --preset presets/effects/glitch_07_wipe.json --in photo.jpg --out wipe.gif \
  --frames 20 --axis param --param wipe.progress --from 0 --to 1 --curve linear
```

The palette is resolved once, on the first frame, so the colours cannot flicker part-way through a
loop. The walk also stops one step short of where it began, so the wrap from the last frame back to
the first does not repeat a frame.

Two loops illustrate it, and one script rebuilds both:

| Wipe | De-trame |
|:---:|:---:|
| ![A front fading a dithered photo toward black](docs/07-loop-wipe.gif) | ![The cell grid refining from one block to 200 and back](docs/08-loop-cells.gif) |
| `wipe.progress` 0 → 0.8 → 0 | `cell_displace.cells` 1 → 200 → 1 |

```bash
python tools/make_loop_docs.py
```

The script is the recipe, so neither GIF is an orphan binary: both loops are deterministic — the
builtin PICO-8 palette, `bayer_8`, no random draw and no clock — and the same source photo with
the same Pillow gives the same bytes.

## Presets

`presets/starter/` holds twelve presets, four per mode, and keeps holding twelve: they are the
reference set this README and the tests describe. Three more folders put examples beside them:
plain JSON files, every setting of which is also in the window.

| Folder | What it holds | Render one |
|---|---|---|
| `presets/starter/` | twelve: four Dither, four Glitch, four Glyph | `lattice dither render --preset presets/starter/dither_01_gameboy_bayer8.json --in photo.jpg --out out.png` |
| `presets/placement/` | five, one per placement geometry | `lattice dither render --preset presets/placement/dither_10_spiral_pico8.json --in photo.jpg --out spiral.png` |
| `presets/stroke/` | two: a banded tube and a decorative line | `lattice dither render --preset presets/stroke/dither_15_tube_gameboy.json --in photo.jpg --out tube.png` |
| `presets/effects/` | five: the four new Glitch effects and one chain | `lattice glitch render --preset presets/effects/glitch_09_echo_wipe.json --in photo.jpg --out echo.png` |

Use them as they are, or as a starting point for your own.

## PhotoCraft and DesignCraft

Lattice can send an image to, and receive one from, **PhotoCraft** and **DesignCraft** (the
ArtCraft suite), over their local control server. It looks for them at startup. If they are not
installed, nothing breaks — you simply do not get the host buttons.

## Project status

- Version 1.1.0.
- 2537 tests passing, 2 skipped, run by CI on Linux and Windows on every push.
- One Python package (`lattice`), one command line (`lattice`), one window.

## License

Dual-licensed under **MIT OR Apache-2.0**. You may choose either.
