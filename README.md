<div align="center">

# Lattice

**Turn any photo into pixel art, ASCII or glitched signal.**

One window, three modes, 42 ready-made looks. Desktop app and command line.

[Download](../../releases) · [Install from source](#install) · [Command line](#command-line)

![Lattice: the Looks drawer on the left, a red riso dither in the middle, the settings on the right](docs/readme/studio-dither.png)

</div>

## How it works

1. **Open** a photo (or drop it on the window).
2. **Pick a look** in the left drawer.
3. **Tweak** if you want, then **Export**.

No layers, no setup. Every change shows up live.

## 42 looks, one click each

![Twelve looks applied to the same photo](docs/readme/looks.jpg)

Looks are sorted into five families (**Arcade, Print, Terminal, Tape, Broken**) and searchable.
Save your own: they show up under **Mine**.

## Three modes

Switch at the top of the right panel. Your image, effects and undo history stay with you.

### Dither: pixel art and print

- **35 algorithms**: error diffusion (Floyd-Steinberg, Atkinson, Stucki, Sierra...), ordered
  (Bayer, blue noise, cluster dot, lines), halftone, and more (Riemersma, dot diffusion, direct
  binary search).
- **23 palettes** (Game Boy, PICO-8, EGA, CGA, Nord, Dracula, Gruvbox...), your own colours, or a
  palette **extracted from the photo**.
- Other ways to draw: plotter strokes (stipple, flow field, hatching), spirals, bricks, weaves,
  sunflower spirals, shaded tubes.

### Glyph: the image made of characters

![Glyph mode, Braille look](docs/readme/studio-glyph.png)

ASCII, Braille, half blocks, quadrants, sextants, shapes or your own text. Choose the character
ramp and the colours, follow the edges of the picture, export as an image or as **plain text**.

### Glitch: break the signal

![Glitch mode, diagonal pixel sort](docs/readme/studio-glitch.png)

Stack effects, drag to reorder, switch them on and off, or limit them to a painted **mask**.

| Family | Effects |
|---|---|
| Analogue and signal | NTSC / VHS, CRT, scanlines, noise |
| Distortion and pixel | pixel sort, byte mosh, JPEG glitch, displacement, cell displacement, channel shift, RGB shift, chromatic aberration, feedback, echo, mirror tile, wipe |
| Colour and light | glow, recolor, posterize, blur, sharpen |
| Print | CMYK halftone |

Effects work in all three modes, not only Glitch.

## Transparent images (RGBA)

Lattice keeps transparency from import to export, with premultiplied alpha inside spatial effects.

- **Import**: transparent PNG, WebP and TIFF files keep their alpha channel end to end.
- **Clean edges**: 35 dithering algorithms avoid halos on cutout contours, and 22 effects run in
  premultiplied RGBA (luminous glow, pixel sort, channel shifts).
- **Transparent renderers**: Glyph, Bitmask and Plotter render on a transparent background as
  RGBA PNG and SVG.
- **Preview and export**: a neutral checkerboard sits under transparent images in Before, After
  and Split views; Bake keeps RGBA; export transparent PNG, WebP, APNG and GIF, optionally
  flattened onto a colour (Flatten). PhotoCraft and DesignCraft exchange RGBA layers back and forth.

## Explore without fear

| Action | Shortcut | What it does |
|---|---|---|
| Randomize | `Ctrl+Shift+M` | A brand new combination |
| Vary | `Ctrl+M` | A gentle variation of the current one |
| Reroll seed | `R` | Same settings, different randomness |
| Snapshots | | Keep versions and jump back to them |
| Before / After / Split | `Shift+Space` | Compare with the original |
| Bake | `Ctrl+B` | Use the result as the new source and go further |
| Undo / Redo | `Ctrl+Z` / `Ctrl+Shift+Z` | |
| Looks drawer | `L` | Show or hide |

## Export

- **PNG**, **WebP** and **SVG**, rendered at full resolution; raster exports keep transparency
  with an optional **Flatten** onto a colour
- **APNG** and **GIF** animations, transparent when the render carries alpha
- **Print PNG** and **Risograph** spot-colour plates
- **Plain text** (Glyph)
- From the command line: **GIF / APNG loops**, **WebP** output, **video** (needs ffmpeg),
  **plotter SVG**, `--flatten #RRGGBB` and whole folders at once

| Wipe loop | Detail loop |
|:---:|:---:|
| ![A wipe fading a dithered photo to black](docs/07-loop-wipe.gif) | ![Cells going from one block to fine detail and back](docs/08-loop-cells.gif) |

## Install

### Download

Grab a file from the [Releases page](../../releases). No Python needed.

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

## Command line

The same presets, scriptable. No display needed.

```bash
# Dither one photo
lattice dither render --preset presets/looks/06_accent_rouge_riso.json --in photo.jpg --out riso.png

# Turn it into glyphs
lattice glyph render --preset presets/looks/03_braille_midnight.json --in photo.jpg --out braille.png

# Make a looping GIF
lattice glitch loop --preset presets/starter/glitch_01_vhs_soft.json --in photo.jpg --out loop.gif --frames 8

# Process a video
lattice dither video --preset presets/starter/dither_01_gameboy_bayer8.json --in clip.mp4 --out out.mp4
```

With the downloaded binary, type `lattice-cli` instead of `lattice`. Run `lattice <mode> --help`
for every command. More presets live in [`presets/`](presets/).

## Also

- Interface in **English** and **French** (Help > Language).
- Talks to **PhotoCraft** and **DesignCraft** when they are running: fetch an image, send it back.

## License

**MIT OR Apache-2.0**, your choice.
