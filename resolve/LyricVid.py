# LyricVid panel for DaVinci Resolve (Workspace > Scripts > LyricVid)
# Installed by:  python lyricvid_templates.py install
#
# Builds a lyric-video timeline inside Resolve:
#   V1 Background (blurred album art) | V2..Vn Media (your pictures/clips, cut on the beat)
#   "Next line" (small preview of the coming lyric) | "Lyrics" (one animated title per line)
#   A1 the song, with section markers on the timeline and beat/bar markers on the song clip.
# Every part can be redone on its own, so media you placed by hand is never thrown away.
import importlib.util
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback

LYRICVID_HOME = r"__LYRICVID_HOME__"
if LYRICVID_HOME not in sys.path:
    sys.path.insert(0, LYRICVID_HOME)

import lyricvid as LV  # noqa: E402

LYRIC_TRACK, NEXT_TRACK, BG_TRACK = "Lyrics", "Next line", "Background"
SECTION_COLOR, BAR_COLOR, BEAT_COLOR = "Sky", "Cream", "Sand"


# --------------------------------------------------------------------------- Resolve handles

def get_resolve():
    g = globals()
    if g.get("resolve"):
        return g["resolve"]
    try:
        return app.GetResolve()  # noqa: F821
    except Exception:
        import DaVinciResolveScript as dvr  # type: ignore
        return dvr.scriptapp("Resolve")


resolve = get_resolve()
fu = globals().get("fu") or globals().get("fusion") or resolve.Fusion()
bmd = globals().get("bmd")
if bmd is None:
    import DaVinciResolveScript as bmd  # type: ignore  # noqa: F811


def project():
    return resolve.GetProjectManager().GetCurrentProject()


def pool():
    return project().GetMediaPool()


def all_pool_clips(folder=None):
    folder = folder or pool().GetRootFolder()
    for c in folder.GetClipList() or []:
        yield c
    for sub in folder.GetSubFolderList() or []:
        yield from all_pool_clips(sub)


def title_templates():
    """Fusion titles sitting in the Media Pool (placing titles at exact times needs one)."""
    out = []
    for c in all_pool_clips():
        try:
            typ = (c.GetClipProperty("Type") or "").lower()
        except Exception:
            typ = ""
        if "title" in typ or "fusion" in typ or "generator" in typ:
            out.append(c)
    out.sort(key=lambda c: (not c.GetName().startswith("LyricVid"), c.GetName()))
    return out


def installed_template_names():
    try:
        return sorted(f[:-8] for f in os.listdir(os.path.join(LYRICVID_HOME, "templates")) if f.endswith(".setting"))
    except OSError:
        return []


def template_from_effects(name):
    """Try to get a Media Pool item for an installed title without the user dragging it in."""
    p, mp = project(), pool()
    keep = p.GetCurrentTimeline()
    tmp = mp.CreateEmptyTimeline("_lyricvid_tmp")
    if not tmp:
        return None
    p.SetCurrentTimeline(tmp)
    try:
        item = tmp.InsertFusionTitleIntoTimeline(name)
        return item.GetMediaPoolItem() if item else None
    finally:
        if keep:
            p.SetCurrentTimeline(keep)
        mp.DeleteTimelines([tmp])


def find_pool_title(name):
    for c in title_templates():
        if c.GetName().lower() == name.lower():
            return c
    return None


def import_files(paths):
    """Import (or reuse) files in the Media Pool; returns {path: MediaPoolItem}."""
    want = {os.path.normcase(os.path.abspath(p)): p for p in paths}
    found = {}
    for c in all_pool_clips():
        try:
            fp = c.GetClipProperty("File Path")
        except Exception:
            fp = ""
        key = os.path.normcase(os.path.abspath(fp)) if fp else None
        if key in want:
            found[want[key]] = c
    missing = [p for p in paths if p not in found]
    if missing:
        for c in pool().ImportMedia(missing) or []:
            key = os.path.normcase(os.path.abspath(c.GetClipProperty("File Path")))
            if key in want:
                found[want[key]] = c
    return found


# --------------------------------------------------------------------------- timeline helpers

def fps_of(tl):
    try:
        return float(tl.GetSetting("timelineFrameRate"))
    except Exception:
        return 30.0


def clip_fps(mpi, default):
    try:
        return float(mpi.GetClipProperty("FPS")) or default
    except Exception:
        return default


_END_EXCLUSIVE = None   # how this Resolve reads AppendToTimeline's endFrame; learned from the first clip


def append_clips(tl, infos, probe=True):
    """AppendToTimeline, but each info gives 'length' (timeline frames) instead of 'endFrame'.

    Source frames run at the clip's own rate, which can differ from the timeline's (titles take the
    project rate, e.g. 24 fps on a 30 fps timeline). Rounding that conversion down leaves 1-2 frame
    gaps between back-to-back clips, so the source range is rounded up and the clip is then trimmed
    to its exact length.

    Resolve 21 treats endFrame as exclusive; older builds may treat it as inclusive. The first clip
    placed with probe=True tells us which. Clips that run to the end of their media (the song, the
    background) can't tell, because Resolve clamps them to the source, so those pass probe=False."""
    global _END_EXCLUSIVE
    mp = pool()
    tf = fps_of(tl)

    def src_frames(info):
        return max(1, math.ceil(info["length"] * clip_fps(info["mediaPoolItem"], tf) / tf - 1e-6))

    def entry(info, exclusive):
        d = {k: v for k, v in info.items() if k != "length"}
        d["endFrame"] = info["startFrame"] + src_frames(info) - (0 if exclusive else 1)
        return d

    placed = []
    infos = list(infos)
    want = {round(i["recordFrame"]): i["length"] for i in infos}
    if probe and _END_EXCLUSIVE is None and infos:
        first = infos[0]
        got = mp.AppendToTimeline([entry(first, True)]) or []
        if got:
            src = got[0].GetDuration() * clip_fps(first["mediaPoolItem"], tf) / tf
            _END_EXCLUSIVE = src < src_frames(first) + 0.5
            if not _END_EXCLUSIVE:          # one source frame too long: redo it the inclusive way
                tl.DeleteClips(got, False)
                got = mp.AppendToTimeline([entry(first, False)]) or []
            infos = infos[1:]
        placed += got
    if infos:
        exclusive = _END_EXCLUSIVE is not False
        placed += mp.AppendToTimeline([entry(i, exclusive) for i in infos]) or []
    for it in placed:                       # trim the rounded-up source range to the exact length
        extra = it.GetDuration() - want.get(it.GetStart(), it.GetDuration())
        if extra > 0:
            it.SetRightOffset(it.GetRightOffset() + extra)
    return placed


def wrap(text, limit):
    if limit <= 0 or len(text) <= limit or "\n" in text:
        return text
    mid = len(text) // 2
    left, right = text.rfind(" ", 0, mid + 1), text.find(" ", mid)
    cut = left if (right == -1 or (left != -1 and mid - left <= right - mid)) else right
    return text if cut <= 0 else text[:cut] + "\n" + text[cut + 1:]


def find_track(tl, name):
    for k in range(1, tl.GetTrackCount("video") + 1):
        if tl.GetTrackName("video", k) == name:
            return k
    return None


def ensure_track(tl, name, below=None):
    k = find_track(tl, name)
    if k:
        return k
    if below and find_track(tl, below):
        idx = find_track(tl, below)
        if tl.AddTrack("video", {"index": idx}) and tl.GetTrackName("video", idx) != below:
            tl.SetTrackName("video", idx, name)
            return idx
    tl.AddTrack("video")
    k = tl.GetTrackCount("video")
    tl.SetTrackName("video", k, name)
    return k


def clear_track(tl, k, only_from=None):
    items = tl.GetItemListInTrack("video", k) or []
    if only_from:
        keep = []
        for it in items:
            mpi = it.GetMediaPoolItem()
            fp = (mpi.GetClipProperty("File Path") if mpi else "") or ""
            if not os.path.normcase(fp).startswith(os.path.normcase(only_from)):
                keep.append(it)
        items = [it for it in items if it not in keep]
    if items:
        tl.DeleteClips(items, False)


def comp_of(item):
    try:
        return item.GetFusionCompByIndex(1)
    except Exception:
        return None


def tools_of(comp, reg_id):
    try:
        return list((comp.GetToolList(False, reg_id) or {}).values())
    except Exception:
        return []


def set_clip_text(item, text):
    comp = comp_of(item)
    if not comp:
        return False
    followers = tools_of(comp, "StyledTextFollower")
    for f in followers:
        f.SetInput("Text", text)
    if followers:
        return True
    tps = tools_of(comp, "TextPlus")
    for t in tps:                      # karaoke: both layers carry the text
        t.SetInput("StyledText", text)
    return bool(tps)


def fit_stretchers(item):
    """A KeyStretcher plays the title's whole template (0..SourceEnd) squeezed or stretched to the
    clip. Resolve limits every tool to the clip's own length, though, so on a clip shorter than the
    template the tools feeding the stretcher get asked for frames past their range and the whole
    frame renders opaque black. Widening their range to the template length fixes that."""
    comp = comp_of(item)
    stretchers = tools_of(comp, "KeyStretcher") if comp else []
    if not stretchers:
        return
    try:
        need = max(float(s.GetInput("SourceEnd") or 0) for s in stretchers)
    except Exception:
        return
    for t in (comp.GetToolList(False) or {}).values():
        try:
            a = t.GetAttrs()
            if a.get("TOOLS_RegID") in ("KeyStretcher", "MediaOut"):
                continue
            end = (a.get("TOOLNT_Region_End") or {}).get(1)
            if end is not None and end < need:
                t.SetInput("GlobalOut", need)
        except Exception:
            pass


def line_pitch(item, settings):
    """Height of one line of the clip's main text, in the frame-height units Text+ positions use.
    Text+ Size is relative to the frame width; one line is about 0.83 of it (measured, Open Sans)."""
    try:
        size = float(comp_of(item).FindTool("LyricText").GetInput("Size"))
    except Exception:
        size = 0.07
    return size * 0.83 * settings.get("width", 1920) / settings.get("height", 1080)


def style_clip(item, center=None, size_mul=None, alpha=None):
    """Position/size/opacity overrides on the title's main Text+ (next-line preview, vertical)."""
    comp = comp_of(item)
    if not comp:
        return
    tps = tools_of(comp, "TextPlus")
    main = comp.FindTool("LyricText") or (tps[0] if tps else None)
    if not main:
        return
    if center:
        main.SetInput("Center", {1: center[0], 2: center[1]})
    if size_mul:
        try:
            main.SetInput("Size", float(main.GetInput("Size")) * size_mul)
        except Exception:
            pass
    if alpha is not None:   # clip opacity: Text+ Alpha1 alone does nothing visible (colour is premultiplied)
        item.SetProperty("Opacity", alpha * 100)


def piece_spans(shown, words):
    """Character span in the shown text (uppercased, wrapped) of each timed word, or of each piece of a
    word timed in pieces ('por' + 'tion'), so every piece lights up at its own time."""
    spans, pos = [], 0
    for _t, w in words:
        cont = w.startswith(LV.JOIN)
        piece = w[len(LV.JOIN):] if cont else w
        if not cont:
            while pos < len(shown) and shown[pos].isspace():
                pos += 1
        end = min(len(shown), pos + len(piece))
        spans.append((pos, end))
        pos = end
    return spans


def key_karaoke(item, line, shown, fps, frames, highlight=True):
    """Key the karaoke highlight ('End' = fraction of characters shown) to each word's start time."""
    comp = comp_of(item)
    hl = comp.FindTool("LyricHighlight") if comp else None
    if not hl:
        return False
    base = int(comp.GetAttrs().get("COMPN_RenderStart", 0) or 0)
    comp.Lock()
    try:
        dim = comp.FindTool("LyricText")
        if dim:     # styles added to the pool before the premultiply fix still carry a straight colour
            a = float(dim.GetInput("Alpha1") or 1)
            rgb = [float(dim.GetInput(ch) or 0) for ch in ("Red1", "Green1", "Blue1")]
            if a < 1 and max(rgb) > a + 1e-6:
                for ch, v in zip(("Red1", "Green1", "Blue1"), rgb):
                    dim.SetInput(ch, v * a)
        hl.AddModifier("End", "BezierSpline")
        if not highlight:
            hl.SetInput("End", 0.0, base)
        else:
            total = max(1, len(shown))
            words = line["words"]
            spans = piece_spans(shown, words)
            keys = {0: 0.0}
            for k, (t, _w) in enumerate(words[:len(spans)]):
                a = max(0, int(round((t - line["start"]) * fps)))
                nxt = words[k + 1][0] if k + 1 < len(words) else min(line["end"], t + 0.8)
                b = max(a + 1, min(frames - 2, int(round((nxt - line["start"]) * fps))))
                keys[a] = spans[k][0] / total
                keys[b] = spans[k][1] / total
            if spans:
                keys[max(keys) + 1] = 1.0
            for f in sorted(keys):
                hl.SetInput("End", keys[f], base + f)
        merge = comp.FindTool("LyricMerge")
        if merge and frames > 12:
            merge.AddModifier("Blend", "BezierSpline")
            for f, v in ((0, 0.0), (4, 1.0), (frames - 7, 1.0), (frames - 1, 0.0)):
                merge.SetInput("Blend", v, base + f)
    finally:
        comp.Unlock()
    return True


# --------------------------------------------------------------------------- building blocks

def parse_section_styles(text):
    """'Chorus=LyricVid Big Center; Verse=LyricVid Rise' -> [('chorus', name), ...]"""
    out = []
    for part in re.split(r"[;\n]", text or ""):
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip() and v.strip():
                out.append((k.strip().lower(), v.strip()))
    return out


def resolve_section_templates(styles, default, log):
    cache = {}
    for _, name in styles:
        if name in cache:
            continue
        mpi = find_pool_title(name)
        if not mpi and name in installed_template_names():
            try:
                mpi = template_from_effects(name)
            except Exception:
                mpi = None
        if not mpi:
            log(f"  section style '{name}' is not in the Media Pool - using the main style instead")
        cache[name] = mpi or default
    return cache


def place_lyrics(tl, template, song, settings, o, log):
    styles = parse_section_styles(o["sections"])
    by_name = resolve_section_templates(styles, template, log)

    def template_for(section):
        """The style of the most specific matching name: 'Chorus 3' beats 'Chorus'."""
        sec = (section or "").lower()
        hits = [(len(prefix), name) for prefix, name in styles if sec.startswith(prefix)
                and (len(sec) == len(prefix) or not sec[len(prefix)].isalnum())]   # 'Verse 1' isn't 'Verse 1b'
        return by_name[max(hits)[1]] if hits else template

    lyr = ensure_track(tl, LYRIC_TRACK)
    clear_track(tl, lyr)
    nxt_track = find_track(tl, NEXT_TRACK)
    if o["next_line"]:
        nxt_track = ensure_track(tl, NEXT_TRACK, below=LYRIC_TRACK)
        lyr = find_track(tl, LYRIC_TRACK)
    if nxt_track:
        clear_track(tl, nxt_track)
    tl.DeleteMarkersByColor(SECTION_COLOR)

    vertical = settings.get("height", 1080) > settings.get("width", 1920)
    center = o.get("center") or ((0.5, 0.30) if vertical else None)
    fps, t0 = fps_of(tl), tl.GetStartFrame()
    lines = LV.timed_lines(song, settings)
    placed = 0
    for n, line in enumerate(lines, 1):
        fa, fb = int(round(line["start"] * fps)), int(round(line["end"] * fps))
        frames = fb - fa
        if frames < 2:
            continue
        shown = wrap(line["text"].upper() if o["upper"] else line["text"], o["wrap"])
        tpl = template_for(line["section"])
        items = append_clips(tl, [{"mediaPoolItem": tpl, "startFrame": 0, "length": frames,
                                   "trackIndex": lyr, "recordFrame": t0 + fa}])
        if not items:
            log(f"  could not place line {n}")
            continue
        it = items[0]
        set_clip_text(it, shown)
        fit_stretchers(it)
        key_karaoke(it, line, shown, fps, frames)
        if center:
            style_clip(it, center=center)
        try:                                # Resolve refuses names with : ? and other filename characters
            it.SetName(f"{n:03d} " + re.sub(r'[\\/:*?"<>|]', "", line["text"])[:40])
        except Exception:
            pass
        if o["next_line"] and line["next"] and (line["next_gap"] or 0) < 3:
            # the preview is 60% size, so it fits more characters on a line before wrapping
            nshown = wrap(line["next"].upper() if o["upper"] else line["next"],
                          int(o["wrap"] / 0.6) if o["wrap"] > 0 else 0)
            pv = append_clips(tl, [{"mediaPoolItem": tpl, "startFrame": 0, "length": frames,
                                    "trackIndex": nxt_track, "recordFrame": t0 + fa}])
            if pv:
                set_clip_text(pv[0], nshown)
                fit_stretchers(pv[0])
                key_karaoke(pv[0], line, nshown, fps, frames, highlight=False)
                c = center or (0.5, 0.18)
                # both texts are centred on their position, so each extra line grows half a line
                # towards the other one: move the preview down by that much
                pitch = line_pitch(it, settings)
                gap = (0.07 if not vertical else 0.05) + (shown.count("\n") + 0.6 * nshown.count("\n")) * pitch / 2
                style_clip(pv[0], center=(c[0], c[1] - gap), size_mul=0.6, alpha=0.5)
        placed += 1
        if n % 10 == 0:
            log(f"  placed {n}/{len(lines)} lines...")
    for t, label in LV.section_markers(song):
        tl.AddMarker(int(round(t * fps)), SECTION_COLOR, label, "", 1)
    return placed


def song_item(tl):
    items = tl.GetItemListInTrack("audio", 1) or []
    return items[0] if items else None


def add_beat_markers(tl, folder, mode, log):
    it = song_item(tl)
    if not it or mode == "none":
        return
    beats = LV.ensure_beats(folder, log)
    it.DeleteMarkersByColor(BAR_COLOR)
    it.DeleteMarkersByColor(BEAT_COLOR)
    fps = fps_of(tl)
    for t in beats.get("bars", []):
        it.AddMarker(int(round(t * fps)), BAR_COLOR, "Bar", "", 1)
    if mode == "beats":
        bars = set(round(b, 3) for b in beats.get("bars", []))
        for t in beats.get("beats", []):
            if round(t, 3) not in bars:
                it.AddMarker(int(round(t * fps)), BEAT_COLOR, "Beat", "", 1)
    log(f"  beat markers on the song clip (~{beats.get('tempo', 0):.0f} BPM)")


def add_background(tl, folder, settings, song, log):
    path = os.path.join(folder, "background.mp4")
    if not os.path.exists(path):
        if not LV.render_background(folder, settings, song.duration, log):
            log("  no album art (cover.jpg) in the project - background skipped")
            return
    mpi = import_files([path]).get(path)
    k = ensure_track(tl, BG_TRACK)
    clear_track(tl, k, only_from=folder)
    fps = fps_of(tl)
    append_clips(tl, [{"mediaPoolItem": mpi, "startFrame": 0,
                       "length": int(round(song.duration * fps)), "trackIndex": k,
                       "recordFrame": tl.GetStartFrame()}], probe=False)
    log("  album art background placed on V1")


def add_media(tl, folder, o, log):
    plan = LV.plan_media(folder, every=o["every"], mode=o["media_mode"], kenburns=o["kenburns"],
                         shuffle=o["shuffle"], log=log)
    pool_items = import_files(sorted(set(p["file"] for p in plan)))
    k = ensure_track(tl, "Media 1")
    clear_track(tl, k, only_from=os.path.join(folder, "media"))
    fps, t0 = fps_of(tl), tl.GetStartFrame()
    infos = []
    for p in plan:
        mpi = pool_items.get(p["file"])
        if not mpi:
            continue
        cf = clip_fps(mpi, fps)
        rec_a, rec_b = int(round(p["start"] * fps)), int(round(p["end"] * fps))   # no 1-frame overlaps
        a = int(round(p["in"] * cf))
        infos.append({"mediaPoolItem": mpi, "startFrame": a,
                      "length": max(1, rec_b - rec_a),
                      "trackIndex": k, "recordFrame": t0 + rec_a})
    placed = append_clips(tl, infos)
    log(f"  placed {len(placed)} media clips on 'Media 1' (cut every {o['every']} beats)")


def load(folder):
    return LV.load_project(folder)


def build_timeline(folder, template, o, log):
    if o["vertical"]:
        LV.update_settings(folder, {"width": 1080, "height": 1920, "vertical": True})
    song, settings, audio = load(folder)
    p, mp = project(), pool()
    name = f"{song.artist} - {song.title}".strip(" -") or "Lyric Video"
    mp.SetCurrentFolder(mp.AddSubFolder(mp.GetRootFolder(), f"LyricVid - {name}") or mp.GetRootFolder())
    song_clip = import_files([str(audio)]).get(str(audio))
    if not song_clip:
        raise RuntimeError(f"Resolve could not import {audio}")

    tl = mp.CreateEmptyTimeline(f"{name} (lyric video)") or mp.CreateEmptyTimeline(f"{name} ({os.getpid()})")
    p.SetCurrentTimeline(tl)
    tl.SetSetting("useCustomSettings", "1")
    tl.SetSetting("timelineResolutionWidth", str(settings["width"]))
    tl.SetSetting("timelineResolutionHeight", str(settings["height"]))
    if not tl.SetSetting("timelineFrameRate", str(settings["fps"])):
        log(f"  note: kept the project's frame rate ({tl.GetSetting('timelineFrameRate')} fps)")

    layers = int(o["layers"])
    while tl.GetTrackCount("video") < layers + 1:
        tl.AddTrack("video")
    tl.SetTrackName("video", 1, BG_TRACK)
    for k in range(2, layers + 2):
        tl.SetTrackName("video", k, f"Media {k - 1}")
    tl.SetTrackName("audio", 1, "Song")

    fps = fps_of(tl)
    append_clips(tl, [{"mediaPoolItem": song_clip, "startFrame": 0,
                       "length": int(round(song.duration * fps)), "mediaType": 2,
                       "trackIndex": 1, "recordFrame": tl.GetStartFrame()}], probe=False)
    n = place_lyrics(tl, template, song, settings, o, log)
    log(f"  {n} lyric clips")
    step(lambda: add_beat_markers(tl, folder, o["beat_markers"], log), log)
    if o["background"]:
        step(lambda: add_background(tl, folder, settings, song, log), log)
    if o["media"]:
        step(lambda: add_media(tl, folder, o, log), log)
    log(f"Done: timeline '{tl.GetName()}'.")


def current_lyric_timeline():
    tl = project().GetCurrentTimeline()
    if not tl or find_track(tl, LYRIC_TRACK) is None:
        raise RuntimeError("Open the lyric-video timeline first (it needs a track named 'Lyrics').")
    return tl


def step(fn, log):
    """Run an optional part; a failure there shouldn't lose the rest of the build."""
    try:
        fn()
    except Exception as e:
        log(f"  skipped: {e}")
        print(traceback.format_exc())


# --------------------------------------------------------------------------- where you left off

PROJECTS = os.path.join(LYRICVID_HOME, "projects")
LAST_FOLDER_FILE = os.path.join(PROJECTS, ".panel_last_folder")


def read_project_json(f):
    try:
        with open(os.path.join(f, "project.json"), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def write_project_key(f, key, value):
    proj = read_project_json(f)
    if proj:
        proj[key] = value
        with open(os.path.join(f, "project.json"), "w", encoding="utf-8") as fh:
            json.dump(proj, fh, indent=2, ensure_ascii=False)


def remember_folder(f):
    try:
        os.makedirs(PROJECTS, exist_ok=True)
        with open(LAST_FOLDER_FILE, "w", encoding="utf-8") as fh:
            fh.write(f)
    except OSError:
        pass


def link_timeline(f, tl, lyrics_placed=False):
    """Note in project.json which Resolve project/timeline this folder built, so the panel can find
    the folder again, and when the lyrics were last placed (to spot a newer lyrics.lrc)."""
    link = read_project_json(f).get("resolve") or {}
    if link.get("timeline") != tl.GetName():
        link = {}
    link.update({"project": project().GetName(), "timeline": tl.GetName()})
    if lyrics_placed:
        link["lyrics_from"] = os.path.getmtime(os.path.join(f, "lyrics.lrc"))
    write_project_key(f, "resolve", link)


def guess_folder():
    """The LyricVid folder behind the open timeline: the one that built it, else the one whose song
    name the timeline carries, else one used in this Resolve project, else the last one used."""
    p = project()
    tl = p.GetCurrentTimeline() if p else None
    pname, tname = (p.GetName() if p else ""), (tl.GetName() if tl else "")
    best, best_score = None, 0
    try:
        names = sorted(os.listdir(PROJECTS))
    except OSError:
        names = []
    for d in names:
        f = os.path.join(PROJECTS, d)
        proj = read_project_json(f)
        if not proj:
            continue
        link = proj.get("resolve") or {}
        song_name = f"{proj.get('artist', '')} - {proj.get('title', '')}".strip(" -")
        score = 0
        if tname and link.get("timeline") == tname and link.get("project") == pname:
            score = 3
        elif tname and song_name and tname.startswith(song_name):
            score = 2
        elif pname and link.get("project") == pname:
            score = 1
        if score > best_score:
            best, best_score = f, score
    if best:
        return best
    try:
        with open(LAST_FOLDER_FILE, encoding="utf-8") as fh:
            last = fh.read().strip()
        return last if os.path.isfile(os.path.join(last, "project.json")) else None
    except OSError:
        return None


def python_has(py, module):
    """Whether the Python command py can import module (checked without importing it)."""
    probe = f"import importlib.util, sys; sys.exit(0 if importlib.util.find_spec({module!r}) else 1)"
    try:
        return subprocess.run(py + ["-c", probe], capture_output=True, timeout=30,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def whisper_python():
    """A Python on this PC that has stable-ts installed, as a command list, or None."""
    return python_with("stable_whisper")


def python_with(*modules):
    """A Python on this PC that can import all of modules, as a command list, or None. Resolve runs this
    panel in its own Python, which often lacks yt-dlp, stable-ts or demucs, so look on the PATH too."""
    cands = []
    if os.path.basename(sys.executable or "").lower().startswith("python"):
        cands.append([sys.executable])
    for name in ("python", "python3"):
        w = shutil.which(name)
        if w and "windowsapps" not in w.lower() and [w] not in cands:   # skip the Microsoft Store stub
            cands.append([w])
    if shutil.which("py"):
        cands.append([shutil.which("py"), "-3"])
    for c in cands:
        if all(python_has(c, m) for m in modules):
            return c
    return None


class ElevatedProcess:
    """A process started through the Windows admin (UAC) prompt, with Popen's poll()/returncode."""

    def __init__(self, exe, params, cwd):
        import ctypes
        from ctypes import wintypes

        class SHELLEXECUTEINFOW(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("fMask", ctypes.c_ulong), ("hwnd", wintypes.HWND),
                        ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR),
                        ("lpParameters", wintypes.LPCWSTR), ("lpDirectory", wintypes.LPCWSTR),
                        ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE), ("lpIDList", ctypes.c_void_p),
                        ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY), ("dwHotKey", wintypes.DWORD),
                        ("hIcon", wintypes.HANDLE), ("hProcess", wintypes.HANDLE)]
        info = SHELLEXECUTEINFOW(cbSize=ctypes.sizeof(SHELLEXECUTEINFOW), fMask=0x40,  # SEE_MASK_NOCLOSEPROCESS
                                 lpVerb="runas", lpFile=exe, lpParameters=params, lpDirectory=cwd, nShow=1)
        if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(info)):
            err = ctypes.GetLastError()
            raise RuntimeError("The administrator prompt was declined, so Whisper didn't run." if err == 1223
                               else f"Couldn't start Whisper as administrator (Windows error {err}).")
        self._ctypes, self._handle, self.returncode = ctypes, info.hProcess, None

    def poll(self):
        if self.returncode is None and self._handle:
            code = self._ctypes.c_ulong()
            self._ctypes.windll.kernel32.GetExitCodeProcess(self._handle, self._ctypes.byref(code))
            if code.value != 259:                                   # STILL_ACTIVE
                self.returncode = code.value
                self._ctypes.windll.kernel32.CloseHandle(self._handle)
                self._handle = None
        return self.returncode


def start_cli_job(py, cli_args, admin=False, title="LyricVid", done="Done. Go back to Resolve and click Refresh.",
                  failed="Something went wrong, see above."):
    """Run `lyricvid.py <cli_args>` in its own console window, so Resolve isn't frozen while it works.
    With admin, Windows asks for administrator rights first (needed where stable-ts is installed for
    all users). Returns an object with poll()/returncode, as Popen has."""
    args = py + [os.path.join(LYRICVID_HOME, "lyricvid.py")] + list(cli_args)
    if os.name != "nt":
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        return subprocess.Popen(args, cwd=LYRICVID_HOME, env=env)
    run = " ".join(f'"{a}"' for a in args)
    bat = os.path.join(tempfile.gettempdir(), f"lyricvid_{cli_args[0]}.bat")
    with open(bat, "w", encoding="utf-8") as fh:      # an elevated window doesn't inherit our environment
        fh.write(f"@echo off\r\nchcp 65001 >nul\r\ntitle {title}\r\n"
                 f'cd /d "{LYRICVID_HOME}"\r\nset PYTHONIOENCODING=utf-8\r\nset PYTHONUNBUFFERED=1\r\n'
                 f"{run}\r\nset CODE=%errorlevel%\r\necho.\r\n"
                 f"if %CODE% neq 0 (echo {failed}) else (echo {done})\r\n"
                 "pause\r\nexit /b %CODE%\r\n")
    if admin:
        return ElevatedProcess("cmd.exe", f'/c "{bat}"', LYRICVID_HOME)
    return subprocess.Popen(["cmd", "/c", bat], cwd=LYRICVID_HOME, creationflags=subprocess.CREATE_NEW_CONSOLE)


def start_words_job(py, f, admin=False, extra=()):
    """Whisper word timing (`lyricvid.py words <folder>`) in its own console window."""
    return start_cli_job(py, ["words", f] + list(extra), admin, "LyricVid - Whisper word times",
                         "Done. Go back to Resolve, click Refresh, then Re-time lyrics.",
                         "Something went wrong, see above. lyrics.lrc.bak has the timing from before.")


def lyrics_stale(f, tl):
    """True when lyrics.lrc was saved after the lyrics were last placed on this timeline."""
    try:
        link = read_project_json(f).get("resolve") or {}
        return bool(tl and link.get("timeline") == tl.GetName() and link.get("lyrics_from")
                    and os.path.getmtime(os.path.join(f, "lyrics.lrc")) > link["lyrics_from"] + 1)
    except OSError:
        return False


def song_sections(song):
    """Section names in song order, each once: ['Verse 1', 'Pre-Chorus 1', 'Chorus 1', ...]."""
    out = []
    for l in song.lines:
        if l.section and l.section not in out:
            out.append(l.section)
    return out


def section_choices(names):
    """What the section picker offers: each kind of section ('Chorus', covering Chorus 1-3) first,
    then every single section. Returns [(shown text, name to use), ...]."""
    groups = {}
    for n in names:
        base = re.sub(r"\s*\d+\w?$", "", n).strip() or n
        groups.setdefault(base, []).append(n)
    out = []
    for base, members in groups.items():
        if len(members) > 1 or members[0] != base:
            out.append((f"{base}  (all {len(members)})" if len(members) > 1 else base, base))
    taken = {name for _, name in out}
    out += [(n, n) for n in names if n not in taken]
    return out


def split_section_styles(text):
    """'Chorus=LyricVid Karaoke; Bridge=X' -> [('Chorus', 'LyricVid Karaoke'), ('Bridge', 'X')], case kept."""
    out = []
    for part in re.split(r"[;\n]", text or ""):
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip() and v.strip():
                out.append((k.strip(), v.strip()))
    return out


def with_section_style(text, section, style):
    """Set (or with style None, remove) one section's style in the Section styles text."""
    pairs = [(k, v) for k, v in split_section_styles(text) if k.lower() != section.lower()]
    if style:
        pairs.append((section, style))
    return "; ".join(f"{k}={v}" for k, v in pairs)


def status_text(f):
    if not f:
        return ("No LyricVid project picked yet. Make one under 1. Song, or click Browse... "
                "and pick a folder in " + PROJECTS + ".")
    try:
        song, _s, _a = load(f)
    except Exception as e:
        return f"Can't read the project in {f}: {e}"
    proj = read_project_json(f)
    lyr = [l for l in song.lines if l.text]
    sections = len({l.section for l in lyr if l.section})
    words = sum(1 for l in lyr if l.words)
    lrc_time = os.path.getmtime(os.path.join(f, "lyrics.lrc"))
    out = [f"{song.artist} - {song.title}    (folder: {os.path.basename(f)})",
           f"Lyrics: {len(lyr)} lines, {sections} sections, {words} with word times. "
           f"Timing from {proj.get('timing_source', '?')}. lyrics.lrc saved "
           f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(lrc_time))}."]
    tl = project().GetCurrentTimeline()
    if tl and find_track(tl, LYRIC_TRACK):
        def count(name_test):
            return sum(len(tl.GetItemListInTrack("video", k) or []) for k in range(1, tl.GetTrackCount("video") + 1)
                       if name_test(tl.GetTrackName("video", k)))
        out.append(f"Open timeline '{tl.GetName()}': {count(lambda n: n == LYRIC_TRACK)} lyric clips, "
                   f"{count(lambda n: n.startswith('Media'))} media clips, "
                   f"background {'yes' if count(lambda n: n == BG_TRACK) else 'no'}.")
        if lyrics_stale(f, tl):
            out.append("lyrics.lrc changed after the lyrics were last placed here: click Re-time lyrics.")
    elif tl:
        out.append(f"The open timeline '{tl.GetName()}' has no Lyrics track: open the lyric-video timeline, "
                   "or click Build new timeline.")
    else:
        out.append("No timeline is open. Click Build new timeline.")
    hist = proj.get("history") or []
    if hist:
        out.append("Recent:")
        out += [f"  {h.get('time', '')}  {h.get('what', '')}" for h in reversed(hist[-8:])]
    return "\n".join(out)


# --------------------------------------------------------------------------- UI

ui = fu.UIManager
disp = bmd.UIDispatcher(ui)

LABEL_W = 128      # width of the label column, so every row lines up


def label(text, w=LABEL_W, id_=None):
    props = {"Text": text, "Weight": 0, "MinimumSize": [w, 0], "MaximumSize": [w, 10000]}
    if id_:
        props["ID"] = id_
    return ui.Label(props)


def row(text, *widgets, id_=None):
    """One labelled row: a fixed-width label, then the widgets sharing the rest of the width.
    With id_, the label gets that ID so the whole row can be hidden."""
    return ui.HGroup({"Weight": 0}, [label(text, id_=id_)] + list(widgets))


def tip(widget_props, text):
    widget_props["ToolTip"] = text
    return widget_props


def heading(text):
    return ui.Label({"Text": f"<b>{text}</b>", "Weight": 0, "MinimumSize": [0, 22]})


def check(id_, text, on=False, tooltip=""):
    return ui.CheckBox({"ID": id_, "Text": text, "Checked": on, "Weight": 1, "ToolTip": tooltip})


MAIN_STYLE = "(main style)"


win = disp.AddWindow({"ID": "LyricVidWin", "WindowTitle": "LyricVid", "Geometry": [160, 40, 660, 960]}, ui.VGroup([
    heading("Where you left off"),
    ui.TextEdit({"ID": "Status", "ReadOnly": True, "Weight": 3, "MinimumSize": [0, 150]}),

    ui.HGroup({"Weight": 0}, [
        heading("1. Song"),
        ui.Label({"Text": "", "Weight": 1}),
        ui.Button(tip({"ID": "NewSong", "Text": "New song...", "Weight": 0},
                      "Make a new project from a YouTube Music link and the lyrics"))]),
    row("Project folder", ui.LineEdit(tip({"ID": "Folder", "Weight": 1},
                                          "The LyricVid project folder (the one with project.json)")),
        ui.Button(tip({"ID": "Browse", "Text": "Browse...", "Weight": 0}, "Pick another project folder")),
        ui.Button(tip({"ID": "OpenFolder", "Text": "Open", "Weight": 0}, "Show the folder in Explorer"))),
    row("Timing", ui.Button(tip({"ID": "Sync", "Text": "Fix timing by ear", "Weight": 1},
                                "Opens sync.html: play the song and tap Space on each line. "
                                "Then click Save lyrics.lrc there.")),
        ui.Button(tip({"ID": "LoadTiming", "Text": "Load saved timing...", "Weight": 1},
                      "Pick the lyrics.lrc that sync.html saved (usually in Downloads). "
                      "The old one is kept as lyrics.lrc.bak."))),
    row("Word times", ui.Button(tip({"ID": "Whisper", "Text": "Run Whisper (stable-ts)", "Weight": 1},
                                    "Finds when each word is sung, for karaoke. Takes a few minutes in its own "
                                    "window; Resolve stays usable. The old lyrics.lrc is kept as lyrics.lrc.bak.")),
        check("WhisperAdmin", "Run as administrator", os.name == "nt",
              "Needed when stable-ts is installed for all users. Windows asks for permission first.")),
    row("Whisper model", ui.ComboBox(tip({"ID": "WhisperModel", "Weight": 0},
                                         "Bigger places words better but is slower, and downloads once: "
                                         "base ~140 MB, small ~460 MB, medium ~1.5 GB, large-v3 ~3 GB. "
                                         "Models are kept in the tool's models folder and reused.")),
        check("WhisperVad", "Voice detection", False,
              "Silero voice detection keeps words out of silences. Use it with a vocals file or Separate "
              "vocals: on a full song it can take the music for silence."),
        ui.Button(tip({"ID": "Vocals", "Text": "Vocals file...", "Weight": 0},
                      "Align against a vocals-only stem: the biggest help with music. "
                      "It is copied into the project folder as vocals.wav (or .mp3...).")),
        ui.Button(tip({"ID": "Models", "Text": "Models...", "Weight": 0},
                      "See every model word timing can use, where it comes from, and download the ones you want"))),
    row("", ui.Label({"ID": "VocalsInfo", "Text": "", "Weight": 3}),
        check("WhisperDemucs", "Separate vocals", False,
              "No vocals file? demucs pulls the vocals out of the song first, so Whisper hears no instruments. "
              "Slower; needs  pip install demucs  once.")),

    heading("2. Look"),
    row("Installed style", ui.ComboBox(tip({"ID": "Style", "Weight": 1},
                                           "Title styles from presets.json, installed with lyricvid_templates.py")),
        ui.Button(tip({"ID": "UseStyle", "Text": "Add to pool", "Weight": 0},
                      "Put this style in the Media Pool so the panel can place it"))),
    row("Main style (pool)", ui.ComboBox(tip({"ID": "Template", "Weight": 1},
                                             "The style used for every lyric, except sections given their own below")),
        ui.Button(tip({"ID": "Refresh", "Text": "Refresh", "Weight": 0},
                      "Re-read the Media Pool and the project status"))),
    ui.Label({"ID": "Hint", "WordWrap": True, "Weight": 0, "MinimumSize": [0, 52], "Text":
              "No title in the Media Pool yet. If 'Add to pool' can't do it: drag the style from "
              "Effects > Titles > LyricVid onto any timeline, delete it there (it stays in the Media Pool), "
              "then click Refresh. A Text+ you styled yourself works too."}),
    row("Song sections", ui.Label({"ID": "SectionList", "Text": "", "WordWrap": True, "Weight": 1, "MinimumSize": [0, 34]})),
    row("Style a section", ui.ComboBox(tip({"ID": "SecPick", "Weight": 1},
                                           "A section name covers every section that starts with it: "
                                           "'Chorus' is Chorus 1, 2 and 3")),
        ui.ComboBox(tip({"ID": "SecStyle", "Weight": 1}, "Style for that section. (main style) removes it.")),
        ui.Button(tip({"ID": "SecSet", "Text": "Set", "Weight": 0}, "Add this section's style to the list below"))),
    row("Section styles", ui.LineEdit(tip({"ID": "Sections", "Weight": 1,
                                           "PlaceholderText": "Chorus=LyricVid Karaoke; Bridge=LyricVid Spin In"},
                                          "Section=Style pairs, separated by ;  The most specific name wins, "
                                          "so 'Chorus 3' beats 'Chorus'."))),
    row("Text", check("Upper", "UPPERCASE"),
        check("NextLine", "Show next line", True, "The coming lyric, small and dimmed, under the current one"),
        check("Vertical", "Vertical 9:16", tooltip="1080x1920 for Shorts, Reels and TikTok")),
    row("Wrap after", ui.SpinBox(tip({"ID": "Wrap", "Minimum": 0, "Maximum": 200, "Value": 42, "Weight": 0},
                                     "Longer lines break in two near the middle")),
        ui.Label({"Text": "characters (0 = never)", "Weight": 1})),

    heading("3. Music &amp; media"),
    row("Beat markers", ui.ComboBox(tip({"ID": "BeatMarkers", "Weight": 0},
                                        "Markers on the song clip, for cutting on the beat")),
        check("Background", "Album art background", True, "Blurred album art with the sharp cover on top")),
    row("Media", check("Media", "Auto-place the media/ folder", True,
                       "Put the pictures and clips from the project's media/ folder on the Media tracks"),
        ui.Label({"Text": "Tracks", "Weight": 0}),
        ui.SpinBox(tip({"ID": "Layers", "Minimum": 1, "Maximum": 8, "Value": 2, "Weight": 0},
                       "How many Media tracks to make under the lyrics"))),
    row("Cut every", ui.SpinBox(tip({"ID": "Every", "Minimum": 1, "Maximum": 64, "Value": 8, "Weight": 0},
                                    "8 beats = two bars")),
        ui.Label({"Text": "beats, or by", "Weight": 0}),
        ui.ComboBox(tip({"ID": "MediaMode", "Weight": 0},
                        "beats: every N beats. sections: one per song section. even: spread evenly")),
        ui.Label({"Text": "", "Weight": 1})),
    row("Pictures", check("KenBurns", "Slow zoom/pan", True), check("Shuffle", "Shuffle order")),

    heading("4. Build"),
    ui.HGroup({"Weight": 0}, [
        ui.Button(tip({"ID": "Build", "Text": "Build new timeline", "MinimumSize": [0, 28]},
                      "Makes a new timeline with everything above. Timelines you already have are kept.")),
        ui.Button(tip({"ID": "Update", "Text": "Re-time lyrics", "MinimumSize": [0, 28]},
                      "Replaces only the Lyrics and Next line clips on the open timeline"))]),
    ui.HGroup({"Weight": 0}, [
        ui.Button(tip({"ID": "DoMedia", "Text": "Redo media"}, "Re-place the media/ folder on the open timeline. "
                                                                "Media you added by hand from elsewhere stays.")),
        ui.Button(tip({"ID": "DoBg", "Text": "Redo background"}, "Render and place the album art background again")),
        ui.Button(tip({"ID": "DoBeats", "Text": "Redo beat markers"}, "Replace the beat or bar markers"))]),
    heading("Log"),
    ui.TextEdit({"ID": "Log", "ReadOnly": True, "Weight": 2, "MinimumSize": [0, 80]}),
]))
itm = win.GetItems()
pool_titles = []
CHOICES = {"BeatMarkers": ["bars", "beats", "none"], "MediaMode": ["beats", "sections", "even"],
           "WhisperModel": list(LV.WHISPER_MODELS)}
for wid, items in CHOICES.items():
    for t in items:
        itm[wid].AddItem(t)
DEFAULT_WHISPER_MODEL = "base"      # with a vocals stem, small wasn't better here and took 8x longer


def log(msg):
    itm["Log"].Append(str(msg))
    print("[LyricVid]", msg)


def show_status(f=None):
    f = f if f is not None else current_folder()
    try:
        itm["Status"].PlainText = status_text(f)
    except Exception as e:
        itm["Status"].PlainText = f"(couldn't read the project: {e})"
    stale = False
    try:
        stale = bool(f) and lyrics_stale(f, project().GetCurrentTimeline())
    except Exception:
        pass
    itm["Update"].Text = "Re-time lyrics  (lyrics.lrc changed)" if stale else "Re-time lyrics"
    itm["Update"].StyleSheet = "font-weight: bold; color: #e8a33d;" if stale else ""


section_keys = []      # names behind the section picker's entries


def fill_sections(f):
    """List the song's sections and offer them in the section-style picker."""
    global section_keys
    try:
        names = song_sections(load(f)[0]) if f else []
    except Exception:
        names = []
    itm["SectionList"].Text = ", ".join(names) if names else "(no sections: add [Verse] / [Chorus] headers, " \
                                                             "or blank lines, to the lyrics)"
    choices = section_choices(names)
    section_keys = [key for _, key in choices]
    itm["SecPick"].Clear()
    for shown, _ in choices:
        itm["SecPick"].AddItem(shown)
    show_section_style()


def show_section_style(ev=None):
    """Point the style picker at the style the chosen section has now."""
    i = itm["SecPick"].CurrentIndex
    if not (0 <= i < len(section_keys)):
        return
    current = dict((k.lower(), v) for k, v in split_section_styles(itm["Sections"].Text)).get(section_keys[i].lower())
    names = [MAIN_STYLE] + [c.GetName() for c in pool_titles]
    itm["SecStyle"].CurrentIndex = names.index(current) if current in names else 0


def set_section_style(ev=None):
    i = itm["SecPick"].CurrentIndex
    if not (0 <= i < len(section_keys)):
        return
    style = itm["SecStyle"].CurrentText
    itm["Sections"].Text = with_section_style(itm["Sections"].Text, section_keys[i],
                                              None if style == MAIN_STYLE else style)
    f = current_folder()
    if f:
        remember(f)
    log(f"{section_keys[i]}: {style}. Click Re-time lyrics (or Build) to use it.")


def current_folder():
    f = itm["Folder"].Text.strip().strip('"')
    return f if f and os.path.isfile(os.path.join(f, "project.json")) else None


def refresh(ev=None):
    global pool_titles
    pool_titles = title_templates()
    current = itm["Template"].CurrentText
    itm["Template"].Clear()
    for c in pool_titles:
        itm["Template"].AddItem(c.GetName())
    if not pool_titles:
        itm["Template"].AddItem("(no titles in the Media Pool yet)")
    select_template(current)
    itm["Hint"].Hidden = bool(pool_titles)
    itm["SecStyle"].Clear()
    for n in [MAIN_STYLE] + [c.GetName() for c in pool_titles]:
        itm["SecStyle"].AddItem(n)
    show_section_style()
    if ev is not None:              # the Refresh button: also re-read the project
        check_whisper_job()
        check_new_song_job()
        show_status()


def select_template(name):
    names = [c.GetName() for c in pool_titles]
    if name in names:
        itm["Template"].CurrentIndex = names.index(name)


def use_style(ev=None):
    name = itm["Style"].CurrentText
    if not name:
        return
    log(f"adding '{name}' to the Media Pool...")
    mpi = None
    try:
        mpi = template_from_effects(name)
    except Exception as e:
        log(f"  {e}")
    log("  done." if mpi else "  Resolve didn't allow that from a script. Drag it from Effects > Titles > "
                              "LyricVid onto a timeline, delete it there, then click Refresh.")
    refresh()


def selected_template():
    i = itm["Template"].CurrentIndex
    if 0 <= i < len(pool_titles):
        return pool_titles[i]
    raise RuntimeError("Pick a 'Main style (pool)' first (see the hint under it).")


def opts():
    return {"upper": itm["Upper"].Checked, "wrap": itm["Wrap"].Value, "layers": itm["Layers"].Value,
            "next_line": itm["NextLine"].Checked, "vertical": itm["Vertical"].Checked,
            "sections": itm["Sections"].Text, "beat_markers": itm["BeatMarkers"].CurrentText,
            "background": itm["Background"].Checked, "media": itm["Media"].Checked,
            "every": itm["Every"].Value, "media_mode": itm["MediaMode"].CurrentText,
            "kenburns": itm["KenBurns"].Checked, "shuffle": itm["Shuffle"].Checked}


def folder():
    f = current_folder()
    if not f:
        raise RuntimeError("Choose a LyricVid project folder (one with project.json), or create one above.")
    return f


def remember(f):
    """Keep the panel's choices in project.json so the next session starts the same way."""
    o = opts()
    panel = {k: o[k] for k in ("upper", "wrap", "next_line", "sections", "beat_markers", "background",
                               "media", "layers", "every", "media_mode", "kenburns", "shuffle")}
    panel["template"] = itm["Template"].CurrentText
    panel["whisper_admin"] = bool(itm["WhisperAdmin"].Checked)
    panel["whisper_vad"] = bool(itm["WhisperVad"].Checked)
    panel["whisper_demucs"] = bool(itm["WhisperDemucs"].Checked)
    panel["whisper_model"] = itm["WhisperModel"].CurrentText
    LV.update_settings(f, {"panel": panel})
    remember_folder(f)


def set_combo(wid, text):
    if text in CHOICES[wid]:
        itm[wid].CurrentIndex = CHOICES[wid].index(text)


def recall(f):
    """Load a project folder into the panel: its saved choices, and the status at the top."""
    itm["Folder"].Text = f
    try:
        _, s, _ = LV.load_project(f)
    except Exception:
        show_status(f)
        return
    pnl = s.get("panel", {})
    for key, wid in (("upper", "Upper"), ("next_line", "NextLine"), ("background", "Background"),
                     ("media", "Media"), ("kenburns", "KenBurns"), ("shuffle", "Shuffle"),
                     ("whisper_admin", "WhisperAdmin"), ("whisper_vad", "WhisperVad"),
                     ("whisper_demucs", "WhisperDemucs")):
        if key in pnl:
            itm[wid].Checked = bool(pnl[key])
    for key, wid in (("wrap", "Wrap"), ("every", "Every"), ("layers", "Layers")):
        if key in pnl:
            itm[wid].Value = int(pnl[key])
    if "sections" in pnl:
        itm["Sections"].Text = pnl["sections"]
    if "beat_markers" in pnl:
        set_combo("BeatMarkers", pnl["beat_markers"])
    if "media_mode" in pnl:
        set_combo("MediaMode", pnl["media_mode"])
    set_combo("WhisperModel", pnl.get("whisper_model") or DEFAULT_WHISPER_MODEL)
    if pnl.get("template"):
        select_template(pnl["template"])
    itm["Vertical"].Checked = bool(s.get("vertical") or s.get("height", 1080) > s.get("width", 1920))
    fill_sections(f)
    show_vocals_info(f)
    show_status(f)


def guarded(fn):
    def run(ev=None):
        try:
            fn()
        except Exception as e:
            log(f"ERROR: {e}")
            print(traceback.format_exc())
        show_status()
    return run


new_song_win = None
new_song_job = None     # (process, start time) while a new project is made in its own window


def check_new_song_job():
    """Called on Refresh: open the project a finished New song window made."""
    global new_song_job
    if not new_song_job or new_song_job[0].poll() is None:
        return
    proc, started = new_song_job
    new_song_job = None
    if proc.returncode != 0:
        log("Making the new project failed; its window shows why.")
        return
    made = [os.path.join(PROJECTS, d) for d in os.listdir(PROJECTS)
            if os.path.isfile(os.path.join(PROJECTS, d, "project.json"))
            and os.path.getmtime(os.path.join(PROJECTS, d, "project.json")) >= started - 1]
    if made:
        f = max(made, key=lambda d: os.path.getmtime(os.path.join(d, "project.json")))
        remember_folder(f)
        recall(f)
        log(f"New project ready: {f}. Check the timing (Fix timing by ear) if needed, then Build new timeline.")


def open_new_song(ev=None):
    """A separate small window for starting a new song, so the main panel stays about the open project."""
    global new_song_win
    if new_song_win is not None:
        new_song_win.Show()
        new_song_win.Raise()
        return
    dlg = disp.AddWindow({"ID": "LyricVidNew", "WindowTitle": "LyricVid - new song", "Geometry": [220, 120, 560, 520]},
                         ui.VGroup([
        row("Song link", ui.LineEdit({"ID": "NewUrl", "Weight": 1, "PlaceholderText": "YouTube Music URL"})),
        ui.Label({"Text": "Lyrics: one line per lyric. [Chorus] headers and blank lines start sections. "
                          "A pasted .lrc keeps its times.", "WordWrap": True, "Weight": 0, "MinimumSize": [0, 34]}),
        ui.TextEdit({"ID": "NewLyrics", "Weight": 1}),
        ui.HGroup({"Weight": 0}, [check("NewVertical", "Vertical 9:16", tooltip="1080x1920 for Shorts, Reels and TikTok"),
                                  ui.Button({"ID": "NewCancel", "Text": "Cancel", "Weight": 0}),
                                  ui.Button({"ID": "NewCreate", "Text": "Download && time lyrics", "Weight": 0})]),
        ui.Label({"ID": "NewNote", "Text": "Resolve may look frozen for a minute while the song downloads.",
                  "Weight": 0}),
    ]))
    d = dlg.GetItems()

    def create(ev=None):
        global new_song_job
        url, text = d["NewUrl"].Text.strip(), d["NewLyrics"].PlainText
        if not url or not text.strip():
            d["NewNote"].Text = "Paste a YouTube Music link and the lyrics first."
            return
        if importlib.util.find_spec("yt_dlp") is None:
            # Resolve's Python can't download: make the project with a Python that can, in its own window
            py = python_with("yt_dlp", "numpy")
            if not py:
                d["NewNote"].Text = "yt-dlp isn't installed for any Python on this PC. Run:  pip install -r requirements.txt"
                return
            lyr = os.path.join(tempfile.gettempdir(), "lyricvid_new_lyrics.txt")
            with open(lyr, "w", encoding="utf-8") as fh:
                fh.write(text)
            args = ["new", url, lyr, "--out", PROJECTS] + (["--vertical"] if d["NewVertical"].Checked else [])
            new_song_job = (start_cli_job(py, args, bool(itm["WhisperAdmin"].Checked), "LyricVid - new song",
                                          "Done. Go back to Resolve and click Refresh in the LyricVid panel."),
                            time.time())
            dlg.Hide()
            log("Making the new project in its own window (Resolve's Python can't download songs). "
                "When it says Done, click Refresh here.")
            return
        d["NewNote"].Text = "Working... see the log in the main window."
        log("making a new project... (Resolve may look frozen while the song downloads)")
        try:
            settings = {"width": 1080, "height": 1920, "vertical": True} if d["NewVertical"].Checked else {}
            f = str(LV.create_project(url, text, PROJECTS, settings=settings, log=log))
        except Exception as e:
            log(f"ERROR: {e}")
            print(traceback.format_exc())
            d["NewNote"].Text = f"Didn't work: {e}"
            return
        dlg.Hide()
        remember_folder(f)
        recall(f)
        log(f"project ready: {f}. Check the timing (Fix timing by ear) if needed, then Build new timeline.")

    dlg.On.NewCreate.Clicked = create
    dlg.On.NewCancel.Clicked = lambda ev: dlg.Hide()
    dlg.On.LyricVidNew.Close = lambda ev: dlg.Hide()
    new_song_win = dlg
    dlg.Show()


def on_browse(ev=None):
    d = fu.RequestDir(PROJECTS)
    if d:
        recall(str(d).rstrip("\\/"))


def on_folder_done(ev=None):
    f = current_folder()
    if f:
        recall(f)
    else:
        fill_sections(None)
        show_status(None)


@guarded
def on_build():
    f = folder()
    remember(f)
    build_timeline(f, selected_template(), opts(), log)
    tl = project().GetCurrentTimeline()
    link_timeline(f, tl, lyrics_placed=True)
    LV.add_history(f, f"Built timeline '{tl.GetName()}' in Resolve project '{project().GetName()}' "
                      f"(style {itm['Template'].CurrentText})")


@guarded
def on_update():
    f = folder()
    remember(f)
    song, settings, _ = load(f)
    tl = current_lyric_timeline()
    n = place_lyrics(tl, selected_template(), song, settings, opts(), log)
    link_timeline(f, tl, lyrics_placed=True)
    LV.add_history(f, f"Re-timed {n} lyric clips on '{tl.GetName()}'")
    log(f"Re-timed {n} lyric clips. Other tracks were not touched.")


@guarded
def on_media():
    f = folder()
    remember(f)
    tl = current_lyric_timeline()
    add_media(tl, f, opts(), log)
    link_timeline(f, tl)
    LV.add_history(f, f"Redid media on '{tl.GetName()}' (every {itm['Every'].Value} beats, "
                      f"{itm['MediaMode'].CurrentText})")


@guarded
def on_bg():
    f = folder()
    song, settings, _ = load(f)
    p = os.path.join(f, "background.mp4")
    if os.path.exists(p):
        os.remove(p)
    tl = current_lyric_timeline()
    add_background(tl, f, settings, song, log)
    link_timeline(f, tl)
    LV.add_history(f, f"Redid the background on '{tl.GetName()}'")


@guarded
def on_beats():
    f = folder()
    tl = current_lyric_timeline()
    add_beat_markers(tl, f, itm["BeatMarkers"].CurrentText, log)
    link_timeline(f, tl)
    LV.add_history(f, f"Redid {itm['BeatMarkers'].CurrentText} markers on '{tl.GetName()}'")


@guarded
def on_open():
    os.startfile(folder()) if hasattr(os, "startfile") else None


@guarded
def on_sync():
    LV.export_all(folder(), log)          # always rebuild it, so it shows the current lyrics.lrc
    page = os.path.join(folder(), "sync.html")
    os.startfile(page) if hasattr(os, "startfile") else None
    log("sync.html opened in your browser. It works like Resolve's timeline: Space plays, right-click anything "
        "for options, ? lists the keys. Ctrl+S there saves into lyrics.lrc (pick it the first time); then click "
        "Refresh and Re-time lyrics here.")


whisper_job = None      # (Popen, folder) while stable-ts runs in its own window


@guarded
def on_whisper():
    global whisper_job
    f = folder()
    if whisper_job and whisper_job[0].poll() is None:
        raise RuntimeError("Whisper is still running in its own window. Wait for it to say Done.")
    py = whisper_python()
    if not py:
        raise RuntimeError("stable-ts isn't installed for any Python on this PC. In a terminal run:  "
                           "pip install stable-ts   then click this button again.")
    target = os.path.join(f, "lyrics.lrc")
    shutil.copyfile(target, target + ".bak")
    admin = bool(itm["WhisperAdmin"].Checked)
    if admin:
        log("Windows will ask for administrator rights for the Whisper window...")
    model = itm["WhisperModel"].CurrentText or "base"
    found = LV.find_whisper_model(model)
    log(f"Whisper model '{model}': " + (f"on this PC ({found})." if found else
                                        f"not on this PC yet; it downloads once into {LV.MODELS_DIR / 'whisper'} "
                                        "and stays there."))
    extra = ["--model", model] + (["--vad"] if itm["WhisperVad"].Checked else [])
    if itm["WhisperDemucs"].Checked and not LV.find_vocals(f):
        if not python_has(py, "demucs"):
            raise RuntimeError("'Separate vocals' needs demucs. In an administrator terminal run:  "
                               "pip install demucs   (or untick Separate vocals).")
        extra.append("--demucs")
    whisper_job = (start_words_job(py, f, admin=admin, extra=extra), f)
    remember(f)
    vocals = LV.find_vocals(f)
    log(f"Whisper ({model}{', vocals from ' + vocals.name if vocals else ', full song'}) is finding the word "
        "times in its own window. That takes a few minutes, plus a one-time model download. Resolve stays "
        "usable. When that window says Done, click Refresh, then Re-time lyrics.")


def show_vocals_info(f):
    v = LV.find_vocals(f) if f else None
    itm["VocalsInfo"].Text = (f"Whisper listens to {v.name} (vocals only)." if v else
                              "No vocals file: Whisper hears the whole song.")
    itm["WhisperDemucs"].Enabled = not v


@guarded
def on_vocals():
    f = folder()
    picked = fu.RequestFile(os.path.join(os.path.expanduser("~"), "Downloads"))
    if not picked:
        return
    picked = str(picked)
    ext = os.path.splitext(picked)[1].lower()
    if ext not in (".wav", ".mp3", ".flac", ".m4a", ".ogg"):
        raise RuntimeError("Pick an audio file (.wav, .mp3, .flac, .m4a or .ogg).")
    old = LV.find_vocals(f)
    if old and os.path.normcase(str(old)) != os.path.normcase(picked):
        os.remove(old)
    target = os.path.join(f, "vocals" + ext)
    if os.path.normcase(os.path.abspath(picked)) != os.path.normcase(os.path.abspath(target)):
        shutil.copyfile(picked, target)
    LV.add_history(f, f"Added a vocals stem for Whisper ({os.path.basename(picked)})")
    show_vocals_info(f)
    log(f"Copied the vocals into the project as {os.path.basename(target)}. Click Run Whisper to use it.")


models_win = None
models_rows = []


def fill_models():
    global models_rows
    t = models_win.GetItems()["ModelTree"]
    t.Clear()
    models_rows = LV.model_catalog()
    for r in models_rows:
        it = t.NewItem()
        it.Text[0] = r["id"]
        it.Text[1] = r["use"]
        it.Text[2] = f"{r['mb']:,} MB" if r["mb"] else "?"
        it.Text[3] = "yes" if r["path"] else "-"
        t.AddTopLevelItem(it)
    show_model(None)


def selected_model():
    t = models_win.GetItems()["ModelTree"]
    picked = list((t.SelectedItems() or {}).values())      # CurrentItem() stays on the first row
    it = picked[0] if picked else None
    if not it:
        return None
    return next((r for r in models_rows if r["id"] == it.Text[0]), None)


def show_model(ev=None):
    d = models_win.GetItems()
    r = selected_model()
    d["ModelSource"].Text = r["source"] if r else ""
    d["ModelInfo"].Text = (f"{r['kind']} ({r['id']}). License: {r['license']}. Project: {r['project']}. "
                           + (f"On this PC: {r['path']}" if r["path"] else "Not downloaded yet.")
                           if r else "Pick a model to see where it comes from.")


models_job = None


def open_models(ev=None):
    """A window listing every model word timing can use, with its source, and downloads."""
    global models_win
    if models_win is not None:
        fill_models()
        models_win.Show()
        models_win.Raise()
        return
    dlg = disp.AddWindow({"ID": "LyricVidModels", "WindowTitle": "LyricVid - models", "Geometry": [240, 100, 860, 540]},
                         ui.VGroup([
        ui.Label({"Text": f"Models the word timing can use. Each downloads once into {LV.MODELS_DIR} "
                          "and then runs offline. Whisper also uses models already in its usual cache.",
                  "WordWrap": True, "Weight": 0, "MinimumSize": [0, 34]}),
        ui.Tree({"ID": "ModelTree", "Weight": 1, "RootIsDecorated": False, "AlternatingRowColors": True}),
        ui.HGroup({"Weight": 0}, [ui.Label({"Text": "Source", "Weight": 0, "MinimumSize": [60, 0]}),
                                  ui.LineEdit({"ID": "ModelSource", "ReadOnly": True, "Weight": 1})]),
        ui.Label({"ID": "ModelInfo", "Text": "", "WordWrap": True, "Weight": 0, "MinimumSize": [0, 34]}),
        ui.HGroup({"Weight": 0}, [
            ui.Button({"ID": "ModelGet", "Text": "Download selected", "Weight": 0}),
            ui.Button({"ID": "ModelFolder", "Text": "Open models folder", "Weight": 0}),
            ui.Button({"ID": "ModelRefresh", "Text": "Refresh", "Weight": 0}),
            ui.Label({"Text": "", "Weight": 1}),
            ui.Button({"ID": "ModelClose", "Text": "Close", "Weight": 0})]),
    ]))
    d = dlg.GetItems()
    t = d["ModelTree"]
    t.ColumnCount = 4
    t.SetHeaderLabels(["Model", "Used for", "Size", "On this PC"])
    for col, w in enumerate((120, 470, 80, 80)):
        t.ColumnWidth[col] = w
    models_win = dlg

    def download(ev=None):
        global models_job
        r = selected_model()
        if not r:
            d["ModelInfo"].Text = "Pick a model in the list first."
            return
        if r["path"]:
            d["ModelInfo"].Text = f"{r['id']} is already on this PC: {r['path']}"
            return
        if models_job and models_job.poll() is None:
            d["ModelInfo"].Text = "A download is still running in its own window."
            return
        py = whisper_python()
        if not py:
            d["ModelInfo"].Text = "stable-ts isn't installed for any Python on this PC (pip install stable-ts)."
            return
        if r["id"] == "demucs" and not python_has(py, "demucs"):
            d["ModelInfo"].Text = "demucs isn't installed for that Python (pip install demucs)."
            return
        models_job = start_cli_job(py, ["models", "--get", r["id"]], bool(itm["WhisperAdmin"].Checked),
                                   f"LyricVid - downloading {r['id']}",
                                   "Done. Go back to the LyricVid models window and click Refresh.",
                                   "The download failed, see above.")
        log(f"Downloading {r['id']} ({r['mb'] or '?'} MB) from {r['source']} in its own window.")
        d["ModelInfo"].Text = f"Downloading {r['id']} in its own window. Click Refresh when it says Done."

    def open_folder(ev=None):
        os.makedirs(LV.MODELS_DIR, exist_ok=True)
        os.startfile(str(LV.MODELS_DIR)) if hasattr(os, "startfile") else None

    dlg.On.ModelTree.CurrentItemChanged = show_model
    dlg.On.ModelTree.ItemClicked = show_model
    dlg.On.ModelGet.Clicked = download
    dlg.On.ModelFolder.Clicked = open_folder
    dlg.On.ModelRefresh.Clicked = lambda ev: fill_models()
    dlg.On.ModelClose.Clicked = lambda ev: dlg.Hide()
    dlg.On.LyricVidModels.Close = lambda ev: dlg.Hide()
    fill_models()
    dlg.Show()


def check_whisper_job():
    """Called on Refresh: report a finished Whisper run."""
    global whisper_job
    if whisper_job and whisper_job[0].poll() is not None:
        code, f = whisper_job[0].returncode, whisper_job[1]
        whisper_job = None
        if code == 0:
            log("Whisper finished: word times are in lyrics.lrc. Click Re-time lyrics to use them.")
            fill_sections(f)
        else:
            log(f"Whisper stopped with an error (code {code}); its window shows why. "
                "lyrics.lrc.bak has the timing from before.")


@guarded
def on_load_timing():
    f = folder()
    downloads = os.path.join(os.path.expanduser("~"), "Downloads")
    picked = fu.RequestFile(downloads if os.path.isdir(downloads) else f)
    if not picked:
        return
    picked = str(picked)
    target = os.path.join(f, "lyrics.lrc")
    if os.path.normcase(os.path.abspath(picked)) == os.path.normcase(os.path.abspath(target)):
        raise RuntimeError("That is the project's own lyrics.lrc. Pick the one sync.html saved.")
    LV.parse_lyrics(open(picked, encoding="utf-8").read())    # refuse anything that isn't lyrics
    shutil.copyfile(target, target + ".bak")
    shutil.copyfile(picked, target)
    LV.export_all(f, log)
    LV.add_history(f, f"Loaded new timing from {os.path.basename(picked)} (old one in lyrics.lrc.bak)")
    fill_sections(f)
    log("New timing loaded. Click Re-time lyrics to put it on the timeline.")


def on_close(ev):
    disp.ExitLoop()


win.On.LyricVidWin.Close = on_close
win.On.Browse.Clicked = on_browse
win.On.Folder.EditingFinished = on_folder_done
win.On.Refresh.Clicked = refresh
win.On.UseStyle.Clicked = use_style
win.On.Build.Clicked = lambda ev: on_build()
win.On.Update.Clicked = lambda ev: on_update()
win.On.DoMedia.Clicked = lambda ev: on_media()
win.On.DoBg.Clicked = lambda ev: on_bg()
win.On.DoBeats.Clicked = lambda ev: on_beats()
win.On.OpenFolder.Clicked = lambda ev: on_open()
win.On.Sync.Clicked = lambda ev: on_sync()
win.On.LoadTiming.Clicked = lambda ev: on_load_timing()
win.On.Whisper.Clicked = lambda ev: on_whisper()
win.On.Vocals.Clicked = lambda ev: on_vocals()
win.On.Models.Clicked = open_models
win.On.NewSong.Clicked = open_new_song
win.On.SecPick.CurrentIndexChanged = show_section_style
win.On.SecSet.Clicked = set_section_style
win.On.Sections.EditingFinished = show_section_style

for n in installed_template_names():
    itm["Style"].AddItem(n)
refresh()
set_combo("WhisperModel", DEFAULT_WHISPER_MODEL)
start = guess_folder()
if start:
    recall(start)
else:
    fill_sections(None)
    show_status(None)
win.Show()
if not start:
    open_new_song()         # no project yet: start with a new song
disp.RunLoop()
win.Hide()
