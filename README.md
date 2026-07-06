# OrcaSlicer → MakerBot Replicator+ converter

Converts OrcaSlicer's sliced G-code into a `.makerbot` file that MakerBot
Print / the Replicator+'s onboard software can open and print, via an
OrcaSlicer post-processing script plus an importable machine profile.

## What's here

- `postprocessor/gcode_to_makerbot.py` — the converter. Stdlib-only Python 3,
  no dependencies to install. Reads a `.gcode` file and writes a sibling
  `.makerbot` file next to it.
- `profile/MakerBot_Replicator_Plus.orca_printer` — an importable OrcaSlicer
  config bundle: a "MakerBot Replicator+" printer preset (correct bed size,
  start/end G-code, thumbnail sizes) and a "0.20mm Standard @MakerBot
  Replicator+" print preset with the post-processing script already wired up.
- `tests/sample_orcaslicer.gcode` — a small hand-built G-code file, shaped
  like real OrcaSlicer output (thumbnails, `;TYPE:`/`;LAYER_CHANGE` comments,
  temps, retraction), used to sanity-check the converter.

## Setup

1. **Import the profile.** In OrcaSlicer: `File → Import → Import Configs…`
   and pick `profile/MakerBot_Replicator_Plus.orca_printer` (or drag the file
   onto the OrcaSlicer window). This adds a "MakerBot Replicator+" printer
   and a matching process preset. Pick any filament preset you like (PLA to
   start) — the printer profile doesn't depend on a specific one.

2. **Point the post-processing script at your copy of the converter.** Put
   `gcode_to_makerbot.py` somewhere permanent, then in OrcaSlicer go to
   `Print Settings → Output options → Post-processing scripts` and set it to
   the full path of your Python interpreter plus the script (OrcaSlicer
   appends the exported `.gcode` path automatically):

   - Linux/macOS: `python3 /home/you/gcode_to_makerbot.py`
   - Windows: `C:\Python312\python.exe C:\Users\you\gcode_to_makerbot.py`

   (On Linux/macOS you can also `chmod +x gcode_to_makerbot.py` and use its
   path directly, no `python3` prefix needed.)

3. **Slice and export as usual.** After export, a `<name>.makerbot` file
   appears next to the `.gcode` file. Copy that to the Replicator+ (USB
   drive, SD card, or MakerBot Print/cloud) the same way you would a file
   made by MakerBot Print.

Run `python3 postprocessor/gcode_to_makerbot.py --help` to see it invoked
by hand instead of from OrcaSlicer.

## How the conversion works

A `.makerbot` file is a zip archive (rename to `.zip` to inspect one) built
around a `print.jsontoolpath` file: a JSON array of
`{"command": {"function": ..., "parameters": ..., "tags": [...]}}` objects,
plus a `meta.json` describing the job (temperatures, filament use,
estimated duration, bounding box) and a handful of fixed-size PNG
thumbnails. This isn't a documented format — the mapping here comes from
inspecting a real file produced by MakerBot Print for a Replicator+ with a
Smart Extruder+ (`bot_type: "replicator_b"`, `tool_type: "mk13"`), plus the
community [`mbotmake`](https://github.com/charely6/mbotmake) project.

The script walks the G-code line by line, tracking absolute position and
extrusion state (handling both `G90`/`G91` and `M82`/`M83`), and turns each
`G0`/`G1` into a `move` command:

- No extrusion change → tagged `"Travel Move"`.
- Extrusion change with no XY movement → `"Retract"` / `"Restart"`.
- Extrusion change with XY movement → tagged by the active `;TYPE:` comment
  (mapped to MakerBot's `WALL_OUTER_0` / `WALL_INNER_0` / `FILL_0` /
  `TOP_SURFACE_0` / `SUPPORT_0` / `SUPPORT_INTERFACE_0` / `SKIRT_0` /
  `PRIME_TOWER_0` tags).

`M104`/`M109`/`M140`/`M190` feed the reported temperatures, `M106`/`M107`
become `toggle_fan`/`fan_duty` commands, and `;LAYER_CHANGE` comments (which
OrcaSlicer always emits) become the "Layer Section N (N)" progress markers
shown on the printer's screen. Embedded G-code thumbnails (the
`; thumbnail begin WxH ...` blocks OrcaSlicer writes when "G-code
thumbnails" is configured) are extracted and renamed to the exact filenames
MakerBot's software expects; any required size that isn't present is filled
in with a solid placeholder image so the archive always has a complete set.

## Known limitations

- Tuned and tested against the Replicator+ / Smart Extruder+ combination
  only (that's the hardware the reference sample was generated from).
- `slicemetadata.json`, which real MakerBot Print output includes, is
  intentionally omitted — it appears to only be used by MakerBot Print's UI
  to re-open/re-edit a print's settings, not by the printer itself.
- The four "flat" thumbnails and three "isometric" thumbnails are just
  copies of whatever 2D preview OrcaSlicer renders at each configured
  size — there's no true isometric 3D render.
- `model_counts` always reports a single instance; per-object instance
  counts aren't parsed from the G-code.
- Estimated print duration and filament mass are computed from move
  distances/feedrates and filament diameter/density, not measured — treat
  them as rough estimates.
