# Effects presets

Five presets for the four effects the mechanics lot added to the Glitch stack — `echo`,
`tile_mirror`, `wipe` and `cell_displace` — plus one that chains two of them. They are the
visible half of `lattice/effects/`, and they need no new field in the preset format: each one is
a plain `effects` list, in the order the window shows it.

| File | Effect chain | What it shows |
|---|---|---|
| `glitch_05_echo.json` | `echo` — 7 ghosts, decay 0.82, offset 4 × 1, colour fade 0.35 | The frame trailed down-right: every ghost is `(1 - decay) ** i` fainter than the one before and pushed one step further out |
| `glitch_06_tile_mirror.json` | `tile_mirror` — 180 × 120 tile, mirror on, phase 0 | The top-left 180 × 120 block folded and repeated over the whole frame, every other tile reflected, so the seam reads as continuous |
| `glitch_07_wipe.json` | `wipe` — 35°, progress 0.62, feather 6 px, black, from the top-left corner | A soft front stopped a little over halfway: everything the front has crossed is faded toward black |
| `glitch_08_cell_displace.json` | `cell_displace` — 40 × 40 cells, 18 / 10 px, luma, blend 1 | The frame displaced by the mean luma of its own 40 × 40 cells, so it breaks into the blocks that grid drew |
| `glitch_09_echo_wipe.json` | `echo` (5 ghosts, 5 × 2, decay 0.78) then `wipe` (200°, progress 0.55, feather 10, cyan, from the bottom-right corner) | A chain: the trail is laid down first, then the frame is faded toward cyan from the opposite corner |

Render one:

```bash
lattice glitch render \
  --preset presets/effects/glitch_07_wipe.json \
  --in tests/data/baseline/source.png --out wipe.png
```

Any of these numeric parameters can carry a loop instead of a still. This is the whole of
decision D9 (`docs/grill/2026-12-01-lattice-mecaniques.md`): no new animation axis, the generic
`param` walk is enough.

```bash
lattice glitch loop --axis param --param wipe.progress --from 0 --to 1 --curve linear \
  --preset presets/effects/glitch_07_wipe.json \
  --in tests/data/baseline/source.png --out wipe.gif --frames 20
```

`wipe` is a directional **fade**, not a reveal: an effect in a chain is handed the frame as the
earlier effects left it, with nothing behind it, so it can only paint toward `colour` — it can
never bring back a previous state. `echo`'s ghosts obey the same rule: their colour fades toward
the black of the float32 canvas, not toward a layer underneath.

This folder is separate from `presets/starter/`, which stays at twelve presets — four Dither, four
Glitch, four Glyph — and from `presets/placement/` and `presets/stroke/`: adding to `starter` would
make that sentence of the README false. Every preset here names `pixel` with an empty style, so it
renders with the renderer options at their defaults.
