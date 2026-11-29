#!/usr/bin/env python3
"""
Generate DaVinci Resolve title templates (Fusion .setting macros) from presets.json,
and install them plus the LyricVid panel script into Resolve.

  python lyricvid_templates.py build      # writes templates/*.setting
  python lyricvid_templates.py install    # build + copy into Resolve (restart Resolve after)
  python lyricvid_templates.py uninstall
  python lyricvid_templates.py preview    # watch/tweak every style in the browser

Each template is built the way Resolve's own animated titles are:
  StyledTextFollower (per-character animation) -> Text+ -> KeyStretcher
The KeyStretcher keeps the in/out animation the same length whatever the clip length,
so one template works for a 1-second lyric and a 10-second lyric.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "templates"


def resolve_support_dir() -> Path:
    if sys.platform.startswith("win"):
        return Path(os.environ["APPDATA"]) / "Blackmagic Design" / "DaVinci Resolve" / "Support" / "Fusion"
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/Blackmagic Design/DaVinci Resolve/Fusion"
    return Path.home() / ".local/share/DaVinciResolve/Fusion"


# --------------------------------------------------------------------------- Lua-table helpers

def num(v) -> str:
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, int):
        return str(v)
    s = f"{float(v):.6f}".rstrip("0").rstrip(".")
    return s if s not in ("", "-0") else "0"


def qs(s: str) -> str:
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


def spline(name: str, keys: list, ease: str, color=(255, 128, 0)) -> str:
    """BezierSpline modifier. Smooth = flat tangents (ease in/out); linear = straight lines."""
    keys = sorted(([float(f), float(v)] for f, v in keys), key=lambda k: k[0])
    rows = []
    for i, (f, v) in enumerate(keys):
        parts = [num(v)]
        if ease == "linear":
            if i > 0:
                pf, pv = keys[i - 1]
                parts.append(f"LH = {{ {num(f - (f - pf) / 3)}, {num(v - (v - pv) / 3)} }}")
            if i + 1 < len(keys):
                nf, nv = keys[i + 1]
                parts.append(f"RH = {{ {num(f + (nf - f) / 3)}, {num(v + (nv - v) / 3)} }}")
            parts.append("Flags = { Linear = true }")
        else:
            if i > 0:
                parts.append(f"LH = {{ {num(f - (f - keys[i - 1][0]) / 3)}, {num(v)} }}")
            if i + 1 < len(keys):
                parts.append(f"RH = {{ {num(f + (keys[i + 1][0] - f) / 3)}, {num(v)} }}")
        rows.append(f"\t\t\t\t\t\t[{num(f)}] = {{ {', '.join(parts)} }}")
    return (f"\t\t\t\t{name} = BezierSpline {{\n"
            f"\t\t\t\t\tSplineColor = {{ Red = {color[0]}, Green = {color[1]}, Blue = {color[2]} }},\n"
            f"\t\t\t\t\tNameSet = true,\n"
            f"\t\t\t\t\tKeyFrames = {{\n" + ",\n".join(rows) + "\n\t\t\t\t\t}\n\t\t\t\t},\n")


def connect(op: str, source: str = "Value") -> str:
    return f"Input {{ SourceOp = {qs(op)}, Source = {qs(source)}, }}"


def val(v) -> str:
    if isinstance(v, (list, tuple)):
        return f"Input {{ Value = {{ {', '.join(num(x) for x in v)} }}, }}"
    if isinstance(v, str):
        return f"Input {{ Value = {qs(v)}, }}"
    return f"Input {{ Value = {num(v)}, }}"


# --------------------------------------------------------------------------- template builder

def merged(defaults: dict, preset: dict) -> dict:
    p = {**defaults, **preset}
    p["look"] = {**defaults.get("look", {}), **preset.get("look", {})}
    return p


def last_key_frame(per_char: dict) -> float:
    m = 0.0
    for k, v in per_char.items():
        if k == "offset":
            m = max(m, float(v.get("frames", 10)))
        elif v:
            m = max(m, max(float(f) for f, _ in v))
    return m


def build_setting(p: dict) -> str:
    name = "LyricVid" + "".join(ch for ch in p["name"].title() if ch.isalnum())
    look, pc, ease = p["look"], p.get("per_char", {}), p.get("ease", "smooth")
    length = int(p.get("length", 120))
    end = length - 1
    out_frames = int(p.get("out_frames", 8))
    stagger = float(p.get("stagger", 0))
    in_end = last_key_frame(pc)
    # stretch region: after the in-animation (plus some staggered characters), before the fade-out
    stretch_start = min(in_end + stagger * 12 + 1, end / 2)
    stretch_end = max(end - out_frames - 1, stretch_start + 1)

    splines = ""
    follower = [f"\t\t\t\t\t\tDelay = {val(stagger)}",
                "\t\t\t\t\t\tText = Input { Value = StyledText { Value = \"Lyric line\" }, }"]

    if "opacity" in pc:
        splines += spline("LyricOpacity", pc["opacity"], ease, (179, 28, 244))
        follower.append(f"\t\t\t\t\t\tOpacity1 = {connect('LyricOpacity')}")
        if look.get("shadow") or look.get("outline"):
            follower.append(f"\t\t\t\t\t\tOpacity2 = {connect('LyricOpacity')}")
            follower.append(f"\t\t\t\t\t\tOpacity3 = {connect('LyricOpacity')}")
    if "scale" in pc:
        splines += spline("LyricScale", pc["scale"], ease, (28, 53, 243))
        follower += ["\t\t\t\t\t\tTransformSize = Input { Value = 1, }",
                     f"\t\t\t\t\t\tCharacterSizeX = {connect('LyricScale')}",
                     "\t\t\t\t\t\tCharacterSizeY = Input { Expression = \"CharacterSizeX\", }"]
    if "rotation" in pc:
        splines += spline("LyricRotation", pc["rotation"], ease, (243, 200, 28))
        follower += ["\t\t\t\t\t\tTransformRotation = Input { Value = 1, }",
                     f"\t\t\t\t\t\tCharacterAngleZ = {connect('LyricRotation')}"]
    if "offset" in pc:
        dx, dy = pc["offset"]["from"]
        frames = float(pc["offset"].get("frames", 10))
        splines += spline("LyricOffsetDisplacement", [[0, 0], [frames, 1]], ease, (255, 0, 255))
        splines += ("\t\t\t\tLyricOffsetPath = PolyPath {\n\t\t\t\t\tDrawMode = \"InsertAndModify\",\n\t\t\t\t\tInputs = {\n"
                    f"\t\t\t\t\t\tDisplacement = {connect('LyricOffsetDisplacement')},\n"
                    "\t\t\t\t\t\tPolyLine = Input { Value = Polyline { Points = {\n"
                    f"\t\t\t\t\t\t\t{{ Linear = true, X = {num(dx - 0.5)}, Y = {num(dy - 0.5)} }},\n"
                    "\t\t\t\t\t\t\t{ Linear = true, X = -0.5, Y = -0.5 }\n"
                    "\t\t\t\t\t\t} }, },\n\t\t\t\t\t},\n\t\t\t\t},\n")
        follower += ["\t\t\t\t\t\tTransform1 = Input { Value = 1, }",
                     f"\t\t\t\t\t\tOffset1 = {connect('LyricOffsetPath', 'Position')}"]

    # whole-title fade-out at the end of the clip (Blend fades every element incl. shadow)
    splines += spline("LyricFadeOut", [[0, 1], [max(end - out_frames, 1), 1], [end, 0]], "smooth", (90, 200, 90))

    r, g, b = look.get("color", [1, 1, 1])
    text = [
        f"\t\t\t\t\t\tGlobalOut = {val(end)}",
        "\t\t\t\t\t\tWidth = Input { Value = 1920, }",
        "\t\t\t\t\t\tHeight = Input { Value = 1080, }",
        "\t\t\t\t\t\tUseFrameFormatSettings = Input { Value = 1, }",
        f"\t\t\t\t\t\tBlend = {connect('LyricFadeOut')}",
        f"\t\t\t\t\t\tStyledText = {connect('LyricFollower', 'StyledText')}",
        f"\t\t\t\t\t\tFont = {val(look.get('font', 'Open Sans'))}",
        f"\t\t\t\t\t\tStyle = {val(look.get('style', 'Bold'))}",
        f"\t\t\t\t\t\tSize = {val(look.get('size', 0.07))}",
        f"\t\t\t\t\t\tCenter = {val(look.get('center', [0.5, 0.18]))}",
        f"\t\t\t\t\t\tCharacterSpacing = {val(look.get('tracking', 1.0))}",
        f"\t\t\t\t\t\tLineSpacing = {val(look.get('line_spacing', 1.0))}",
        "\t\t\t\t\t\tVerticalJustificationNew = Input { Value = 3, }",
        "\t\t\t\t\t\tHorizontalJustificationNew = Input { Value = 3, }",
        f"\t\t\t\t\t\tRed1 = {val(r)}", f"\t\t\t\t\t\tGreen1 = {val(g)}", f"\t\t\t\t\t\tBlue1 = {val(b)}",
    ]
    if look.get("shadow"):
        text += ["\t\t\t\t\t\tEnabled2 = Input { Value = 1, }", "\t\t\t\t\t\tName2 = Input { Value = \"Shadow\", }",
                 "\t\t\t\t\t\tElementShape2 = Input { Value = 0, }", "\t\t\t\t\t\tPosition2 = Input { Value = 1, }",
                 "\t\t\t\t\t\tRed2 = Input { Value = 0, }", "\t\t\t\t\t\tGreen2 = Input { Value = 0, }",
                 "\t\t\t\t\t\tBlue2 = Input { Value = 0, }", "\t\t\t\t\t\tAlpha2 = Input { Value = 0.6, }",
                 "\t\t\t\t\t\tOffset2 = Input { Value = { 0.004, -0.006 }, }"]
    if look.get("outline"):
        text += ["\t\t\t\t\t\tEnabled3 = Input { Value = 1, }", "\t\t\t\t\t\tName3 = Input { Value = \"Outline\", }",
                 "\t\t\t\t\t\tElementShape3 = Input { Value = 1, }", "\t\t\t\t\t\tThickness3 = Input { Value = 0.05, }",
                 "\t\t\t\t\t\tRed3 = Input { Value = 0, }", "\t\t\t\t\t\tGreen3 = Input { Value = 0, }",
                 "\t\t\t\t\t\tBlue3 = Input { Value = 0, }"]

    published = [("LyricText", "StyledText", "Lyric", None), ("LyricText", "Font", "Font", 2),
                 ("LyricText", "Style", None, 2), ("LyricText", "Size", "Size", None),
                 ("LyricText", "Center", "Position", None), ("LyricText", "CharacterSpacing", "Tracking", None),
                 ("LyricText", "LineSpacing", "Line Spacing", None),
                 ("LyricText", "Red1", "Color", 3), ("LyricText", "Green1", None, 3), ("LyricText", "Blue1", None, 3),
                 ("LyricFollower", "Delay", "Stagger (frames per letter)", None)]
    if look.get("shadow"):
        published += [("LyricText", "Enabled2", "Shadow", None), ("LyricText", "Offset2", "Shadow Offset", None)]
    if look.get("outline"):
        published += [("LyricText", "Enabled3", "Outline", None), ("LyricText", "Thickness3", "Outline Thickness", None)]
    inputs = ""
    for i, (op, src, label, group) in enumerate(published, 1):
        inputs += f"\t\t\t\tInput{i} = InstanceInput {{\n\t\t\t\t\tSourceOp = {qs(op)},\n\t\t\t\t\tSource = {qs(src)},\n"
        if label:
            inputs += f"\t\t\t\t\tName = {qs(label)},\n"
        if group:
            inputs += f"\t\t\t\t\tControlGroup = {group},\n"
        inputs += "\t\t\t\t},\n"

    return (
        "{\n\tTools = ordered() {\n"
        f"\t\t{name} = GroupOperator {{\n"
        "\t\t\tCtrlWZoom = false,\n"
        f"\t\t\tInputs = ordered() {{\n{inputs}\t\t\t}},\n"
        "\t\t\tOutputs = {\n\t\t\t\tMainOutput1 = InstanceOutput {\n"
        "\t\t\t\t\tSourceOp = \"LyricStretcher\",\n\t\t\t\t\tSource = \"Result\",\n\t\t\t\t\tName = \"Output\",\n"
        "\t\t\t\t}\n\t\t\t},\n"
        "\t\t\tViewInfo = GroupInfo { Pos = { 0, 0 }, Flags = { AllowPan = false, AutoSnap = true }, Direction = \"Horizontal\", PipeStyle = \"Direct\", Scale = 1, Offset = { 0, 0 } },\n"
        "\t\t\tTools = ordered() {\n"
        + splines +
        "\t\t\t\tLyricFollower = StyledTextFollower {\n\t\t\t\t\tInputs = {\n" + ",\n".join(follower) + ",\n\t\t\t\t\t},\n\t\t\t\t},\n"
        "\t\t\t\tLyricText = TextPlus {\n\t\t\t\t\tNameSet = true,\n\t\t\t\t\tInputs = {\n" + ",\n".join(text) + ",\n\t\t\t\t\t},\n"
        "\t\t\t\t\tViewInfo = OperatorInfo { Pos = { 0, 10 } },\n\t\t\t\t},\n"
        "\t\t\t\tLyricStretcher = KeyStretcher {\n\t\t\t\t\tInputs = {\n"
        f"\t\t\t\t\t\tKeyframes = {connect('LyricText', 'Output')},\n"
        f"\t\t\t\t\t\tSourceEnd = {val(end)},\n"
        f"\t\t\t\t\t\tStretchStart = {val(round(stretch_start, 2))},\n"
        f"\t\t\t\t\t\tStretchEnd = {val(round(stretch_end, 2))},\n"
        "\t\t\t\t\t},\n\t\t\t\t\tViewInfo = OperatorInfo { Pos = { 110, 10 } },\n\t\t\t\t}\n"
        "\t\t\t},\n\t\t}\n\t},\n"
        f"\tActiveTool = {qs(name)}\n}}\n"
    )


def build_karaoke(p: dict) -> str:
    """Two Text+ layers: a dim full line underneath and a bright copy on top whose write-on range
    ('End', 0..1 of the characters) the LyricVid panel keys to each word's start time.
    No KeyStretcher: the keyframes are real song times. The default wipe below is only a placeholder."""
    name = "LyricVid" + "".join(ch for ch in p["name"].title() if ch.isalnum())
    look = p["look"]
    length = int(p.get("length", 120))
    dim = p.get("dim_color", [1, 1, 1])
    dim_a = p.get("dim_alpha", 0.45)
    hi = p.get("highlight_color", [1, 0.84, 0.2])

    def text_tool(tool, color, alpha, extra):
        common = [
            "UseFrameFormatSettings = Input { Value = 1, }", "Width = Input { Value = 1920, }",
            "Height = Input { Value = 1080, }", f"GlobalOut = {val(length - 1)}",
            "StyledText = Input { Value = StyledText { Value = \"Karaoke lyric line\" }, }",
            f"Font = {val(look.get('font', 'Open Sans'))}", f"Style = {val(look.get('style', 'Bold'))}",
            "VerticalJustificationNew = Input { Value = 3, }", "HorizontalJustificationNew = Input { Value = 3, }",
            # Fusion colour is premultiplied: lowering Alpha1 alone still draws solid colour,
            # so scale RGB by alpha too or the dim layer shows full brightness.
            f"Red1 = {val(color[0] * alpha)}", f"Green1 = {val(color[1] * alpha)}",
            f"Blue1 = {val(color[2] * alpha)}", f"Alpha1 = {val(alpha)}",
        ] + extra
        return (f"\t\t\t\t{tool} = TextPlus {{\n\t\t\t\t\tNameSet = true,\n\t\t\t\t\tInputs = {{\n"
                + "".join(f"\t\t\t\t\t\t{x},\n" for x in common) + "\t\t\t\t\t},\n\t\t\t\t},\n")

    base_extra = [f"Size = {val(look.get('size', 0.07))}", f"Center = {val(look.get('center', [0.5, 0.18]))}",
                  f"CharacterSpacing = {val(look.get('tracking', 1.0))}",
                  f"LineSpacing = {val(look.get('line_spacing', 1.0))}"]
    if look.get("shadow"):
        base_extra += ["Enabled2 = Input { Value = 1, }", "Name2 = Input { Value = \"Shadow\", }",
                       "ElementShape2 = Input { Value = 0, }", "Position2 = Input { Value = 1, }",
                       "Red2 = Input { Value = 0, }", "Green2 = Input { Value = 0, }", "Blue2 = Input { Value = 0, }",
                       "Alpha2 = Input { Value = 0.6, }", "Offset2 = Input { Value = { 0.004, -0.006 }, }"]
    # the highlight copies size/position/spacing from the base layer, so they always line up
    hi_extra = ["Size = Input { Expression = \"LyricText.Size\", }",
                "Center = Input { Expression = \"LyricText.Center\", }",
                "CharacterSpacing = Input { Expression = \"LyricText.CharacterSpacing\", }",
                "LineSpacing = Input { Expression = \"LyricText.LineSpacing\", }",
                f"End = {connect('LyricWipe')}"]
    splines = spline("LyricWipe", [[0, 0], [length - 1, 1]], "linear", (255, 200, 0))

    published = [("LyricText", "StyledText", "Lyric", None), ("LyricText", "Font", "Font", 2),
                 ("LyricText", "Style", None, 2), ("LyricText", "Size", "Size", None),
                 ("LyricText", "Center", "Position", None), ("LyricText", "CharacterSpacing", "Tracking", None),
                 ("LyricText", "Red1", "Base Color", 3), ("LyricText", "Green1", None, 3),
                 ("LyricText", "Blue1", None, 3), ("LyricText", "Alpha1", None, 3),
                 ("LyricHighlight", "Red1", "Highlight Color", 4), ("LyricHighlight", "Green1", None, 4),
                 ("LyricHighlight", "Blue1", None, 4),
                 ("LyricHighlight", "Font", "Highlight Font (keep same as Font)", 5),
                 ("LyricHighlight", "Style", None, 5)]
    inputs = ""
    for i, (op, src, label, group) in enumerate(published, 1):
        inputs += f"\t\t\t\tInput{i} = InstanceInput {{\n\t\t\t\t\tSourceOp = {qs(op)},\n\t\t\t\t\tSource = {qs(src)},\n"
        if label:
            inputs += f"\t\t\t\t\tName = {qs(label)},\n"
        if group:
            inputs += f"\t\t\t\t\tControlGroup = {group},\n"
        inputs += "\t\t\t\t},\n"

    return (
        "{\n\tTools = ordered() {\n"
        f"\t\t{name} = GroupOperator {{\n\t\t\tCtrlWZoom = false,\n"
        f"\t\t\tInputs = ordered() {{\n{inputs}\t\t\t}},\n"
        "\t\t\tOutputs = {\n\t\t\t\tMainOutput1 = InstanceOutput {\n"
        "\t\t\t\t\tSourceOp = \"LyricMerge\",\n\t\t\t\t\tSource = \"Output\",\n\t\t\t\t\tName = \"Output\",\n"
        "\t\t\t\t}\n\t\t\t},\n"
        "\t\t\tViewInfo = GroupInfo { Pos = { 0, 0 }, Flags = { AllowPan = false, AutoSnap = true }, Direction = \"Horizontal\", PipeStyle = \"Direct\", Scale = 1, Offset = { 0, 0 } },\n"
        "\t\t\tTools = ordered() {\n"
        + splines
        + text_tool("LyricText", dim, dim_a, base_extra)
        + text_tool("LyricHighlight", hi, 1, hi_extra)
        + "\t\t\t\tLyricMerge = Merge {\n\t\t\t\t\tInputs = {\n"
        f"\t\t\t\t\t\tBackground = {connect('LyricText', 'Output')},\n"
        f"\t\t\t\t\t\tForeground = {connect('LyricHighlight', 'Output')},\n"
        "\t\t\t\t\t\tPerformDepthMerge = Input { Value = 0, },\n"
        "\t\t\t\t\t},\n\t\t\t\t\tViewInfo = OperatorInfo { Pos = { 110, 10 } },\n\t\t\t\t}\n"
        "\t\t\t},\n\t\t}\n\t},\n"
        f"\tActiveTool = {qs(name)}\n}}\n"
    )


def build_all(presets_path: Path = HERE / "presets.json") -> list:
    cfg = json.loads(presets_path.read_text(encoding="utf-8"))
    OUT.mkdir(exist_ok=True)
    for old in OUT.glob("*.setting"):
        old.unlink()
    files = []
    for preset in cfg["presets"]:
        p = merged(cfg.get("defaults", {}), preset)
        path = OUT / f"LyricVid {p['name']}.setting"
        builder = build_karaoke if p.get("type") == "karaoke" else build_setting
        path.write_text(builder(p), encoding="utf-8")
        files.append(path)
    print(f"built {len(files)} templates in {OUT}")
    return files


def install() -> None:
    files = build_all()
    sup = resolve_support_dir()
    tdir = sup / "Templates" / "Edit" / "Titles" / "LyricVid"
    tdir.mkdir(parents=True, exist_ok=True)
    # Clear old styles file by file: Resolve keeps the folder itself open while it runs.
    for old in tdir.glob("*.setting"):
        old.unlink()
    for f in files:
        shutil.copy2(f, tdir / f.name)
    sdir = sup / "Scripts" / "Utility"
    sdir.mkdir(parents=True, exist_ok=True)
    panel = (HERE / "resolve" / "LyricVid.py").read_text(encoding="utf-8")
    panel = panel.replace("__LYRICVID_HOME__", str(HERE))   # goes into a raw string: no escaping
    (sdir / "LyricVid.py").write_text(panel, encoding="utf-8")
    print(f"installed templates -> {tdir}")
    print(f"installed panel     -> {sdir / 'LyricVid.py'}")
    print("Restart DaVinci Resolve. Titles: Effects > Titles > LyricVid ...   Panel: Workspace > Scripts > LyricVid")


def preview(open_browser: bool = True) -> Path:
    """templates/preview.html: every preset animated in the browser, with a live JSON editor."""
    cfg = (HERE / "presets.json").read_text(encoding="utf-8")
    json.loads(cfg)
    OUT.mkdir(exist_ok=True)
    page = (HERE / "preview_template.html").read_text(encoding="utf-8").replace(
        "__PRESETS__", cfg.strip().replace("</", "<\\/"))
    out = OUT / "preview.html"
    out.write_text(page, encoding="utf-8")
    print(f"wrote {out}")
    if open_browser:
        import webbrowser
        webbrowser.open(out.as_uri())
    return out


def uninstall() -> None:
    sup = resolve_support_dir()
    shutil.rmtree(sup / "Templates" / "Edit" / "Titles" / "LyricVid", ignore_errors=True)
    (sup / "Scripts" / "Utility" / "LyricVid.py").unlink(missing_ok=True)
    print("removed LyricVid templates and panel")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "build"
    {"build": build_all, "install": install, "uninstall": uninstall,
     "preview": preview}.get(cmd, lambda: sys.exit(__doc__))()
