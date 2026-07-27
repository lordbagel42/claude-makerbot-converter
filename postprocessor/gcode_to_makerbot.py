#!/usr/bin/env python3
"""Convert OrcaSlicer G-code into a MakerBot Replicator+ .makerbot file.

Intended for use as an OrcaSlicer post-processing script:

    Print Settings -> Output options -> Post-processing scripts:
        /usr/bin/python3 /path/to/gcode_to_makerbot.py

OrcaSlicer appends the exported .gcode file's path as the final argument
when it runs this command, so no extra configuration is required. The
script writes a sibling ``<name>.makerbot`` file next to the .gcode file
and leaves the .gcode file itself untouched.

Can also be run by hand:

    python3 gcode_to_makerbot.py sliced.gcode [-o output.makerbot]

The .makerbot container format was reverse engineered from a file produced
by MakerBot Print for a Replicator+ with a Smart Extruder+ (bot_type
"replicator_b", tool_type "mk13"; the Tough Smart Extruder+ uses
"mk13_impla", selectable with --extruder tough): a zip archive containing

    meta.json             - print/job metadata
    print.jsontoolpath     - JSON array of {"command": {...}} move/action objects
    thumbnail_*.png        - preview images at fixed sizes
    isometric_thumbnail_*.png

There is no public specification for this format; the mapping below is
inferred from that sample plus the community `mbotmake` project.
"""
from __future__ import annotations

import argparse
import base64
import json
import math
import os
import re
import struct
import sys
import zlib
from uuid import uuid4

# --- Machine profile: MakerBot Replicator+ with Smart Extruder+ -----------
# These match the values observed in a real MakerBot Print-generated
# meta.json for this machine/extruder combination.
BOT_TYPE = "replicator_b"

# Smart Extruder+ variants. MakerBot ships two Smart Extruder+ models; each
# reports a distinct tool_type and pairs with a distinct material id:
#   standard - tool_type "mk13",       material "pla"
#   tough    - tool_type "mk13_impla", material "im-pla" (MakerBot Tough,
#              i.e. impact-modified PLA), with a warmer build plane.
# Values for the "tough" profile were taken from a real MakerBot Print
# meta.json (see toughextruder.makerbot).
EXTRUDER_PROFILES = {
    "standard": {"tool_type": "mk13", "material": "pla", "build_plane_temperature": 28},
    "tough": {"tool_type": "mk13_impla", "material": "im-pla", "build_plane_temperature": 40},
}
DEFAULT_EXTRUDER = "tough"

BED_WIDTH_MM = 295.0
BED_DEPTH_MM = 195.0
BED_HEIGHT_MM = 165.0
NEOPREP_VERSION = "1.22.1"
CURAENGINE_VERSION = "5.13.0+636f96"
CURAENGINE_HASH = "636f9608621fd1d6c1b75ad2a969de53beabfbc6"
DULCIFICUM_VERSION = "5.10.2+d96f6a"
DULCIFICUM_HASH = "d96f6a807f9338f4d23a1211eb74fbd760fa777d"

# Feature tags used by the real toolpath, and the acceleration profile
# MakerBot Print associates with each of them. "Retract"/"Restart" moves
# don't get an entry in the real sample, so none is emitted here either.
DEFAULT_ACCEL = {"rate_mm_per_s_sq": {"x": 800, "y": 800}, "max_speed_change_mm_per_s": {"x": 4, "y": 4}}
TRAVEL_ACCEL = {"rate_mm_per_s_sq": {"x": 5000, "y": 5000}, "max_speed_change_mm_per_s": {"x": 4, "y": 4}}
ACCEL_TAGS = [
    "Travel Move", "FILL_0", "PRIME_TOWER_0", "TOP_SURFACE_0",
    "SUPPORT_0", "SUPPORT_INTERFACE_0", "WALL_OUTER_0", "WALL_INNER_0", "SKIRT_0",
]

# Filament densities in g/cm^3, used to estimate extruded mass when the
# gcode doesn't tell us directly.
FILAMENT_DENSITY_G_CM3 = {
    "pla": 1.24, "abs": 1.04, "petg": 1.27, "tpu": 1.21, "asa": 1.07,
    "pc": 1.20, "nylon": 1.14, "pa": 1.14, "hips": 1.03,
}

# Required thumbnail slots: (width, height) -> filename inside the .makerbot.
THUMBNAIL_SLOTS = {
    (90, 90): "thumbnail_90x90.png",
    (140, 106): "thumbnail_140x106.png",
    (212, 300): "thumbnail_212x300.png",
    (960, 1460): "thumbnail_960x1460.png",
    (120, 120): "isometric_thumbnail_120x120.png",
    (320, 320): "isometric_thumbnail_320x320.png",
    (640, 640): "isometric_thumbnail_640x640.png",
}

EPS = 1e-9


def classify_feature(type_comment):
    """Map an OrcaSlicer/PrusaSlicer ``;TYPE:`` value to a MakerBot tag."""
    t = type_comment.lower()
    if "skirt" in t or "brim" in t:
        return "SKIRT_0"
    if "support" in t and "interface" in t:
        return "SUPPORT_INTERFACE_0"
    if "support" in t:
        return "SUPPORT_0"
    if "prime tower" in t or "wipe tower" in t:
        return "PRIME_TOWER_0"
    if "outer wall" in t or "external perimeter" in t or "overhang" in t:
        return "WALL_OUTER_0"
    if "inner wall" in t or "perimeter" in t:
        return "WALL_INNER_0"
    if "top" in t or "bottom" in t:
        return "TOP_SURFACE_0"
    return "FILL_0"


def parse_gcode_axes(tokens):
    """Parse ``X1.2 Y-3 E0.5 F1800`` / ``S220 P0 T1``-style tokens into a dict."""
    out = {}
    for tok in tokens:
        if len(tok) < 2:
            continue
        axis = tok[0].upper()
        if not axis.isalpha():
            continue
        try:
            out[axis] = float(tok[1:])
        except ValueError:
            pass
    return out


def convert_toolpath(lines):
    """Walk gcode lines, return (commands, stats) for the .makerbot toolpath."""
    commands = []
    pos = {"X": 0.0, "Y": 0.0, "Z": 0.0, "E": 0.0}
    feedrate_mm_s = 30.0
    e_relative = False
    xyz_relative = False
    current_tag = "FILL_0"
    layer_index = -1
    last_temp = None
    fan_on = False

    stats = {
        "bed_temp": None,
        "extruder_temp": None,
        "extrusion_mm": 0.0,
        "time_s": 0.0,
        "filament_diameter": 1.75,
        "filament_density": None,
        "material": None,
    }

    def emit(function, parameters, tags, metadata=None):
        commands.append({"command": {
            "function": function,
            "metadata": metadata or {},
            "parameters": parameters,
            "tags": tags,
        }})

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue

        if line.startswith(";"):
            comment = line[1:].strip()
            if comment == "LAYER_CHANGE":
                layer_index += 1
                emit("comment", {"comment": f"Layer Section {layer_index} ({layer_index})"}, [])
            elif comment.startswith("TYPE:"):
                current_tag = classify_feature(comment[len("TYPE:"):].strip())
            elif stats["filament_diameter"] == 1.75 and comment.startswith("filament_diameter"):
                m = re.search(r"=\s*([0-9.]+)", comment)
                if m:
                    stats["filament_diameter"] = float(m.group(1).split(",")[0])
            elif stats["filament_density"] is None and comment.startswith("filament_density"):
                m = re.search(r"=\s*([0-9.]+)", comment)
                if m:
                    stats["filament_density"] = float(m.group(1).split(",")[0])
            elif stats["material"] is None and comment.startswith("filament_type"):
                m = re.search(r"=\s*(\S+)", comment)
                if m:
                    stats["material"] = m.group(1).split(",")[0].lower()
            continue

        code_part = line.split(";", 1)[0].strip()
        tokens = [t for t in code_part.split(" ") if t]
        if not tokens:
            continue
        cmd = tokens[0].upper()

        if cmd in ("G0", "G1"):
            axes = parse_gcode_axes(tokens[1:])
            if "F" in axes:
                feedrate_mm_s = axes["F"] / 60.0
            has_xy = "X" in axes or "Y" in axes
            has_move = has_xy or "Z" in axes or "E" in axes
            if not has_move:
                continue

            prev = dict(pos)
            if "X" in axes:
                pos["X"] = pos["X"] + axes["X"] if xyz_relative else axes["X"]
            if "Y" in axes:
                pos["Y"] = pos["Y"] + axes["Y"] if xyz_relative else axes["Y"]
            if "Z" in axes:
                pos["Z"] = pos["Z"] + axes["Z"] if xyz_relative else axes["Z"]
            if "E" in axes:
                pos["E"] = pos["E"] + axes["E"] if e_relative else axes["E"]

            delta_e = pos["E"] - prev["E"]

            if not has_xy and abs(delta_e) > EPS:
                # Pure retract/restart: no XY travel, only filament moves.
                tag = "Retract" if delta_e < 0 else "Restart"
                emit("move",
                     {"a": delta_e, "feedrate": feedrate_mm_s, "x": 0.0, "y": 0.0, "z": pos["Z"]},
                     [tag],
                     {"relative": {"a": True, "x": True, "y": True, "z": False}})
            elif abs(delta_e) <= EPS:
                emit("move",
                     {"a": 0.0, "feedrate": feedrate_mm_s, "x": pos["X"], "y": pos["Y"], "z": pos["Z"]},
                     ["Travel Move"],
                     {"relative": {"a": True, "x": False, "y": False, "z": False}})
            else:
                emit("move",
                     {"a": delta_e, "feedrate": feedrate_mm_s, "x": pos["X"], "y": pos["Y"], "z": pos["Z"]},
                     [current_tag],
                     {"relative": {"a": True, "x": False, "y": False, "z": False}})
                if delta_e > 0:
                    stats["extrusion_mm"] += delta_e

            if not has_xy and abs(delta_e) > EPS:
                stats["time_s"] += abs(delta_e) / feedrate_mm_s if feedrate_mm_s > 0 else 0.0
            else:
                dist = math.dist((prev["X"], prev["Y"], prev["Z"]), (pos["X"], pos["Y"], pos["Z"]))
                stats["time_s"] += dist / feedrate_mm_s if feedrate_mm_s > 0 else 0.0

        elif cmd == "G90":
            xyz_relative = False
            e_relative = False
        elif cmd == "G91":
            xyz_relative = True
            e_relative = True
        elif cmd == "M82":
            e_relative = False
        elif cmd == "M83":
            e_relative = True
        elif cmd == "G92":
            axes = parse_gcode_axes(tokens[1:])
            for axis, key in (("X", "X"), ("Y", "Y"), ("Z", "Z"), ("E", "E")):
                if axis in axes:
                    pos[key] = axes[axis]

        elif cmd in ("M104", "M109"):
            axes = parse_gcode_axes(tokens[1:])
            temp = axes.get("S")
            index = int(axes.get("T", 0))
            if temp is not None:
                temp = int(temp)
                if temp > 0 and stats["extruder_temp"] is None:
                    stats["extruder_temp"] = temp
                if (index, temp) != last_temp:
                    emit("set_toolhead_temperature", {"index": index, "temperature": temp}, [])
                    last_temp = (index, temp)

        elif cmd in ("M140", "M190"):
            axes = parse_gcode_axes(tokens[1:])
            temp = axes.get("S")
            if temp is not None and temp > 0 and stats["bed_temp"] is None:
                stats["bed_temp"] = int(temp)

        elif cmd == "M106":
            axes = parse_gcode_axes(tokens[1:])
            index = int(axes.get("P", 0))
            value = axes.get("S", 255.0)
            if not fan_on:
                fan_on = True
                emit("toggle_fan", {"index": index, "value": True}, [])
            emit("fan_duty", {"index": index, "value": value}, [])

        elif cmd == "M107":
            if fan_on:
                fan_on = False
            emit("toggle_fan", {"index": 0, "value": False}, [])

        # Anything else (G28 homing, M105 temp report, M84, etc.) has no
        # equivalent in the toolpath format and is intentionally skipped.

    emit("comment", {"comment": "End of print"}, [])
    return commands, stats


def make_solid_png(width, height, rgb=(58, 58, 64)):
    """Minimal stdlib-only encoder for a solid-color PNG (no Pillow dependency)."""
    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data +
                struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    sig = b"\x89PNG\r\n\x1a\n"
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    row = b"\x00" + bytes(rgb) * width
    raw = row * height
    idat = zlib.compress(raw, 6)
    return sig + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def extract_embedded_thumbnails(text):
    """Pull ``; thumbnail begin WxH size`` ... ``; thumbnail end`` PNG blocks."""
    found = {}
    pattern = re.compile(
        r"; thumbnail(?:_JPG|_QOI)? begin\s+(\d+)x(\d+)\s+\d+\s*\n(.*?); thumbnail(?:_JPG|_QOI)? end",
        re.DOTALL,
    )
    for match in pattern.finditer(text):
        w, h, body = int(match.group(1)), int(match.group(2)), match.group(3)
        b64 = "".join(line.strip().lstrip(";").strip() for line in body.splitlines())
        try:
            found[(w, h)] = base64.b64decode(b64)
        except (base64.binascii.Error, ValueError):
            continue
    return found


def build_thumbnails(gcode_text):
    embedded = extract_embedded_thumbnails(gcode_text)
    thumbnails = {}
    for (w, h), name in THUMBNAIL_SLOTS.items():
        thumbnails[name] = embedded.get((w, h)) or make_solid_png(w, h)
    return thumbnails


def build_meta_json(stats, total_commands, material_override=None, extruder=DEFAULT_EXTRUDER):
    profile = EXTRUDER_PROFILES[extruder]
    # The material id must match the extruder (im-pla goes with mk13_impla), so
    # the profile's material wins over gcode-detected filament_type; an explicit
    # --material override still takes precedence.
    material = (material_override or profile["material"]).lower()
    density = stats["filament_density"] or FILAMENT_DENSITY_G_CM3.get(material, 1.24)
    diameter = stats["filament_diameter"]
    area_mm2 = math.pi * (diameter / 2.0) ** 2
    mass_g = stats["extrusion_mm"] * area_mm2 * density / 1000.0

    extruder_temp = stats["extruder_temp"] or 210
    bed_temp = stats["bed_temp"] or 0
    duration = round(stats["time_s"])

    x_max = BED_WIDTH_MM / 2.0
    y_max = BED_DEPTH_MM / 2.0

    bead_mode = {"Travel Move": TRAVEL_ACCEL}
    for tag in ACCEL_TAGS:
        if tag != "Travel Move":
            bead_mode[tag] = DEFAULT_ACCEL

    return {
        "bot_type": BOT_TYPE,
        "platform_temperature": bed_temp,
        "build_plane_temperature": profile["build_plane_temperature"],
        "commanded_duration_s": duration,
        "duration_s": duration,
        "extrusion_distance_mm": stats["extrusion_mm"],
        "extrusion_distances_mm": [stats["extrusion_mm"]],
        "extrusion_mass_g": mass_g,
        "extrusion_masses_g": [mass_g],
        "uuid": str(uuid4()),
        "material": material,
        "materials": [material],
        "extruder_temperature": extruder_temp,
        "extruder_temperatures": [extruder_temp],
        "model_counts": [{"count": 1, "name": "instance0"}],
        "tool_type": profile["tool_type"],
        "tool_types": [profile["tool_type"]],
        "version": "3.0.0",
        "preferences": {
            "instance0": {
                "printMode": "default",
                "machineBounds": [x_max, y_max, -x_max, -y_max],
            }
        },
        "accel_overrider": {
            "bead_mode": bead_mode,
            "rate_mm_per_s_sq": DEFAULT_ACCEL["rate_mm_per_s_sq"],
            "max_speed_change_mm_per_s": DEFAULT_ACCEL["max_speed_change_mm_per_s"],
        },
        "miracle_config": {
            "gaggles": {"instance0": {}},
            "neoprep_version": NEOPREP_VERSION,
            "curaengine_version": CURAENGINE_VERSION,
            "curaengine_hash": CURAENGINE_HASH,
            "dulcificum_version": DULCIFICUM_VERSION,
            "dulcificum_hash": DULCIFICUM_HASH,
        },
        "neoprep_version": NEOPREP_VERSION,
        "curaengine_version": CURAENGINE_VERSION,
        "curaengine_hash": CURAENGINE_HASH,
        "dulcificum_version": DULCIFICUM_VERSION,
        "dulcificum_hash": DULCIFICUM_HASH,
    }


def write_makerbot_file(output_path, commands, meta, thumbnails):
    import zipfile

    toolpath_json = "[\n" + ",\n".join(json.dumps(c, separators=(",", ":")) for c in commands) + "\n]"

    with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("meta.json", json.dumps(meta, indent=4))
        zf.writestr("print.jsontoolpath", toolpath_json)
        for name, data in thumbnails.items():
            zf.writestr(name, data)


def _makerbot_path_for(gcode_path):
    """Swap a ``.gcode`` suffix for ``.makerbot`` (append if not present)."""
    if gcode_path.lower().endswith(".gcode"):
        return gcode_path[: -len(".gcode")] + ".makerbot"
    return gcode_path + ".makerbot"


def resolve_output_path(gcode_path):
    """Decide where to write the .makerbot when the user gave no explicit -o.

    OrcaSlicer/PrusaSlicer run post-processing scripts on a *temporary* copy
    of the gcode living in the system temp folder, and pass that temp path as
    the argument. Writing a sibling file next to it drops the .makerbot in the
    temp folder, where the user never finds it. The real export destination is
    provided in the SLIC3R_PP_OUTPUT_NAME environment variable (for local
    "File" output), so prefer that when it looks like a real path.
    """
    final_name = os.environ.get("SLIC3R_PP_OUTPUT_NAME")
    host = os.environ.get("SLIC3R_PP_HOST", "File")
    if final_name and (host == "File" or os.path.isabs(final_name)):
        return _makerbot_path_for(final_name)
    return _makerbot_path_for(gcode_path)


def convert(gcode_path, output_path=None, material=None, extruder=DEFAULT_EXTRUDER):
    with open(gcode_path, "r", errors="replace") as f:
        text = f.read()
    lines = text.splitlines()

    commands, stats = convert_toolpath(lines)
    meta = build_meta_json(stats, len(commands), material_override=material, extruder=extruder)
    thumbnails = build_thumbnails(text)

    if output_path is None:
        output_path = resolve_output_path(gcode_path)

    write_makerbot_file(output_path, commands, meta, thumbnails)
    return output_path, meta, stats


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("gcode", help="path to the sliced .gcode file (OrcaSlicer appends this automatically)")
    parser.add_argument("-o", "--output", help="output .makerbot path (default: alongside the gcode file)")
    parser.add_argument("--material", help="override detected filament material, e.g. pla, petg, abs")
    parser.add_argument("--extruder", choices=sorted(EXTRUDER_PROFILES), default=DEFAULT_EXTRUDER,
                        help=f"Smart Extruder+ variant (default: {DEFAULT_EXTRUDER}); "
                             "'tough' = Tough Smart Extruder+ / MakerBot Tough (im-pla, mk13_impla)")
    args = parser.parse_args(argv)

    output_path, meta, stats = convert(args.gcode, args.output, args.material, args.extruder)
    print(f"[gcode_to_makerbot] wrote {output_path} "
          f"({meta['tool_type']}/{meta['material']}, "
          f"{meta['extrusion_mass_g']:.1f} g, {meta['duration_s']} s estimated)", file=sys.stderr)


if __name__ == "__main__":
    main(sys.argv[1:])
