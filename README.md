<div align="center">

# Lattice

**Turn any photo or text into pixel art, ASCII, plotter lines or glitched signal.**

One window, three modes, 42 ready-made looks. Desktop app, CLI and native MCP server.

[Download](../../releases) · [Install from source](#install) · [Command line](#command-line) · [MCP server](#mcp-server)

![Lattice: the Looks drawer on the left, a red riso dither in the middle, the settings on the right](docs/readme/studio-dither.png)

</div>

## How it works

1. **Start** from a photo (open, paste with `Ctrl+V`, or drop on the window), one of the **3 built-in samples**, or **File > New from text…** (typographic RGBA canvas).
2. **Pick a look** in the left drawer, or paste a compact 1-line `lattice1:` look code.
3. **Tweak** parameters, stack effects with opacity, blend modes and painted masks, then **Export** or `Ctrl+Drag` the result straight out of the canvas.

Every change shows up live.

## 42 looks, one click each

![Twelve looks applied to the same photo](docs/readme/looks.jpg)

Looks are sorted into five families (**Arcade, Print, Terminal, Tape, Broken**) and searchable. Save your own: they show up under **Mine**, and any look can be copied or pasted as a 1-line `lattice1:` share code.

## Three modes

Switch at the top of the right panel. Your image, effects, masks and undo history stay with you.

### Dither: pixel art, print and plotter

- **39 algorithms**: error diffusion (Floyd-Steinberg, Atkinson, Stucki, Sierra, Ostromoukhov...), ordered (Bayer, blue noise, cluster dot, lines), halftone, procedural fields (**Interleaved Gradient Noise**, **R2 quasirandom**, **Simplex noise**, **Turing reaction-diffusion**), plus Riemersma, dot diffusion and direct binary search.
- **Perceptual matching & portrait prep**: sRGB, Linear, OKLab and **CIEDE2000** with adjustable `(kL, kC, kH)` weights; **Black/White levels**, **B&W channel mixer** (5 film filter presets + R/G/B sliders), and **Crop & Resize**.
- **Palettes**: **23 built-in palettes** (Game Boy, PICO-8, EGA, CGA, Nord, Dracula, Gruvbox...), k-means / median-cut **extraction from the photo**, file import/export (`.hex`, `.gpl`, `.txt` Paint.NET, `.aco` and `.ase` Adobe Swatches), and direct **Lospec** import by slug or URL.
- **11 renderers**: pixels, **plotter** (**5 modes**: stipple, flow field, hatching, **wavy intaglio**, **contour lines**), spirals, bricks, weaves, sunflower spirals, shaded tubes, plus the glyph renderers.

### Glyph: the image made of characters

![Glyph mode, Braille look](docs/readme/studio-glyph.png)

ASCII, Braille, half blocks, quadrants, sextants, geometric shapes or your own text. Includes **CP437**, **PETSCII** and **Box Drawing** ramps, **character offset**, **luma-scaled glyph sizing** (coherent in raster and SVG), edge-following placement, and export as image, SVG, **plain text**, **HTML**, or **ANSI (16, 256 and 24-bit colour)**.

### Glitch: break the signal

![Glitch mode, diagonal pixel sort](docs/readme/studio-glitch.png)

Stack any of the **29 effects**, drag to reorder, toggle them on and off, and adjust per-effect **opacity** and **7 blend modes** (**Normal, Multiply, Screen, Overlay, Difference, Lighten, Darken**). Limit any effect to a mask painted **directly on the preview canvas** (translucent overlay, soft feather brush and eraser) or generated procedurally (**Luminance range, Sobel edges, Blocks, Gradient, Invert**).

| Family | Effects |
|---|---|
| Analogue and signal | NTSC / VHS, CRT, scanlines, noise, **film grain** (with halation) |
| Distortion and pixel | pixel sort, byte mosh, JPEG glitch, displacement, cell displacement, channel shift, RGB shift, chromatic aberration, feedback, echo, mirror tile, wipe, **fluted glass**, **slit scan**, **anaglyph 3D** (Dubois / red-cyan), **pixel outline** |
| Colour and light | glow, recolor (palette, custom, or **24 OKLab Gradient Maps**), posterize, blur, sharpen |
| Halftone and print | CMYK halftone, **photocopy**, **risograph print** (Kubelka-Munk spectral ink overprint) |

Effects, blend modes and masks work in all three modes, not only Glitch.

## Transparent images (RGBA)

Lattice keeps transparency from import to export, with premultiplied alpha inside spatial effects.

- **Import and text**: transparent PNG, WebP, TIFF files and transparent **New from text…** canvases keep their alpha channel end to end.
- **Clean edges**: all 39 dithering algorithms avoid halos on cutout contours, and all 29 effects run in premultiplied RGBA without leaking hidden colour under transparent pixels.
- **Transparent renderers**: Glyph, Bitmask and Plotter render on a transparent background as RGBA PNG and SVG.
- **Preview and export**: a neutral checkerboard sits under transparent images in Before, After and Split views; Bake keeps RGBA; export transparent PNG, WebP, APNG and GIF, optionally flattened onto a colour (**Flatten**). PhotoCraft and DesignCraft exchange RGBA layers back and forth.

## Studio shortcuts and workflow

| Action | Shortcut | What it does |
|---|---|---|
| Randomize | `Ctrl+Shift+M` | A brand new combination |
| Vary | `Ctrl+M` | A gentle variation of the current one |
| Reroll seed | `R` | Same settings, different randomness |
| Copy / Paste image | `Ctrl+C` / `Ctrl+V` | Copy render or paste an image / `lattice1:` look code |
| Drag out | `Ctrl+Drag` | Drag the rendered image straight from the canvas to another app |
| Before / After / Split | `Shift+Space` | Compare with the original |
| Bake | `Ctrl+B` | Use the result as the new source and go further |
| Undo / Redo | `Ctrl+Z` / `Ctrl+Shift+Z` | Full history including effects, opacity, blend modes and masks |
| Looks drawer | `L` | Show or hide |
| Snapshots | | Keep versions and jump back to them |

## Export and batch processing

- **PNG**, **WebP** and smart **SVG** (automatically routed to multi-layer plotter strokes, vector glyph text, or pixel grid), rendered asynchronously at full resolution with optional **Flatten** onto a colour.
- **Animated loops**: **APNG**, **GIF** and **video** (via ffmpeg) directly from the Studio export dialog or CLI.
- **Print & Risograph**: Print PNG with DPI, crop marks and **edge or mirror bleed**; Risograph spot-colour separations (multipage PDF + individual PNG plates + **Multiply** or **Kubelka-Munk Spectral** overprint preview).
- **Text & Terminal**: plain text (`.txt`), **HTML**, and **ANSI** (16-colour, 256-colour, 24-bit truecolour).
- **Batch process**: apply the current look to an entire folder from **File > Batch process…** (async worker with progress bar, cancellation and parallel jobs) or from the CLI (`batch --jobs N`).

| Wipe loop | Detail loop |
|:---:|:---:|
| ![A wipe fading a dithered photo to black](docs/07-loop-wipe.gif) | ![Cells going from one block to fine detail and back](docs/08-loop-cells.gif) |

## Install

### Download

Grab a standalone binary from the [Releases page](../../releases). No Python needed.

| System | App | Command line |
|---|---|---|
| Linux | `Lattice` | `lattice-cli` |
| Windows | `Lattice.exe` | `lattice-cli.exe` |

On Linux: `chmod +x Lattice lattice-cli`.

### From source

Requires Python 3.13 or newer.

```bash
git clone https://github.com/MarinWasAsleep/Lattice.git
cd Lattice
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -e ".[ui]"
lattice-studio
```

For headless CLI or MCP use without Qt, install the core package alone: `pip install -e .`.

## Command line

The same presets, scriptable, with no display required.

```bash
# Dither one photo
lattice dither render --preset presets/looks/06_accent_rouge_riso.json --in photo.jpg --out riso.png

# Export Risograph separations with Kubelka-Munk spectral preview and mirror bleed
lattice dither export-riso --preset presets/looks/06_accent_rouge_riso.json --in photo.jpg --out poster.pdf --mix-mode spectral --bleed-mm 3 --bleed-mode mirror

# Turn a photo into glyphs
lattice glyph render --preset presets/looks/03_braille_midnight.json --in photo.jpg --out braille.png

# Make a looping GIF
lattice glitch loop --preset presets/starter/glitch_01_vhs_soft.json --in photo.jpg --out loop.gif --frames 8

# Batch-process a folder across 4 workers
lattice glitch batch --preset presets/starter/glitch_01_vhs_soft.json --in ./photos --out ./rendered --jobs 4

# Process a video (requires ffmpeg)
lattice dither video --preset presets/starter/dither_01_gameboy_bayer8.json --in clip.mp4 --out out.mp4
```

With the downloaded binary, type `lattice-cli` instead of `lattice`. Run `lattice <mode> --help` for every command. More presets live in [`presets/`](presets/).

## MCP server

Lattice ships a headless stdio [Model Context Protocol](https://modelcontextprotocol.io/) server (`lattice mcp` or `lattice-cli mcp`) with **9 tools** (no Qt dependency):

- Browse curated and user looks, inspect all 39 algorithms, 29 effects and 11 renderers
- Validate presets, render raster / SVG / text (`txt`, `html`, `ansi`, `ansi16`, `ansi256`), build contact sheets, and run Risograph (including `spectral` mixing) or plotter SVG exports (including `wavy_intaglio` and `contour_lines`)

## Also

- Interface in **English** and **French** (Help > Language).
- Talks to **PhotoCraft** and **DesignCraft** when they are running: fetch an image, send a layer back.

## License

**MIT OR Apache-2.0**, your choice.
