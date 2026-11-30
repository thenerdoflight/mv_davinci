# LyricVid panel for DaVinci Resolve (Workspace > Scripts > LyricVid)
# Installed by:  python lyricvid_templates.py install
#
# Builds a lyric-video timeline inside Resolve:
#   V1 Background (blurred album art) | V2..Vn Media (your pictures/clips, cut on the beat)
#   "Next line" (small preview of the coming lyric) | "Lyrics" (one animated title per line)
#   A1 the song, with section markers on the timeline and beat/bar markers on the song clip.
# Every part can be redone on its own, so media you placed by hand is never thrown away.
import json
import math
import os
import re
import sys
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
            spans = [m.span() for m in re.finditer(r"\S+", shown)]
            words = line["words"]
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
        sec = (section or "").lower()
        for prefix, name in styles:
            if sec.startswith(prefix):
                return by_name[name]
        return template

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
    link = proj.get("resolve") or {}
    if tl and find_track(tl, LYRIC_TRACK):
        def count(name_test):
            return sum(len(tl.GetItemListInTrack("video", k) or []) for k in range(1, tl.GetTrackCount("video") + 1)
                       if name_test(tl.GetTrackName("video", k)))
        out.append(f"Open timeline '{tl.GetName()}': {count(lambda n: n == LYRIC_TRACK)} lyric clips, "
                   f"{count(lambda n: n.startswith('Media'))} media clips, "
                   f"background {'yes' if count(lambda n: n == BG_TRACK) else 'no'}.")
        if link.get("timeline") == tl.GetName() and link.get("lyrics_from") and lrc_time > link["lyrics_from"] + 1:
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


def label(text, w=LABEL_W):
    return ui.Label({"Text": text, "Weight": 0, "MinimumSize": [w, 0], "MaximumSize": [w, 10000]})


def row(text, *widgets):
    """One labelled row: a fixed-width label, then the widgets sharing the rest of the width."""
    return ui.HGroup({"Weight": 0}, [label(text)] + list(widgets))


def heading(text):
    return ui.Label({"Text": f"<b>{text}</b>", "Weight": 0, "MinimumSize": [0, 22]})


def check(id_, text, on=False):
    return ui.CheckBox({"ID": id_, "Text": text, "Checked": on, "Weight": 1})


win = disp.AddWindow({"ID": "LyricVidWin", "WindowTitle": "LyricVid", "Geometry": [160, 40, 660, 960]}, ui.VGroup([
    heading("Where you left off"),
    ui.TextEdit({"ID": "Status", "ReadOnly": True, "Weight": 0.35, "MinimumSize": [0, 150]}),

    heading("1. Song"),
    row("Project folder", ui.LineEdit({"ID": "Folder", "Weight": 1}),
        ui.Button({"ID": "Browse", "Text": "Browse...", "Weight": 0}),
        ui.Button({"ID": "OpenFolder", "Text": "Open", "Weight": 0})),
    row("New song: link", ui.LineEdit({"ID": "Url", "Weight": 1, "PlaceholderText": "YouTube Music URL"})),
    ui.HGroup({"Weight": 0.25}, [
        ui.VGroup({"Weight": 0}, [label("Lyrics"),
                                  ui.Label({"Text": "[Chorus] and blank lines start sections", "WordWrap": True, "Weight": 1,
                                            "MinimumSize": [LABEL_W, 0], "MaximumSize": [LABEL_W, 10000],
                                            "Alignment": {"AlignTop": True}})]),
        ui.TextEdit({"ID": "Lyrics", "Weight": 1, "MinimumSize": [0, 70]}),
    ]),
    row("", ui.Button({"ID": "Create", "Text": "Download && time lyrics", "Weight": 1})),

    heading("2. Look"),
    row("Installed style", ui.ComboBox({"ID": "Style", "Weight": 1}),
        ui.Button({"ID": "UseStyle", "Text": "Add to pool", "Weight": 0})),
    row("Main style (pool)", ui.ComboBox({"ID": "Template", "Weight": 1}),
        ui.Button({"ID": "Refresh", "Text": "Refresh", "Weight": 0})),
    ui.Label({"ID": "Hint", "WordWrap": True, "Weight": 0, "MinimumSize": [0, 52], "Text":
              "If 'Add to pool' can't do it: drag the style from Effects > Titles > LyricVid onto any "
              "timeline, delete it there (it stays in the Media Pool), then click Refresh. "
              "A Text+ you styled yourself works too."}),
    row("Section styles", ui.LineEdit({"ID": "Sections", "Weight": 1,
                                       "PlaceholderText": "Chorus=LyricVid Karaoke; Bridge=LyricVid Spin In"})),
    row("Text", check("Upper", "UPPERCASE"), check("NextLine", "Show next line", True),
        check("Vertical", "Vertical 9:16")),
    row("Wrap after", ui.SpinBox({"ID": "Wrap", "Minimum": 0, "Maximum": 200, "Value": 42, "Weight": 0}),
        ui.Label({"Text": "characters (0 = never)", "Weight": 1})),

    heading("3. Music &amp; media"),
    row("Beat markers", ui.ComboBox({"ID": "BeatMarkers", "Weight": 0}),
        check("Background", "Album art background", True)),
    row("Media", check("Media", "Auto-place the media/ folder", True),
        ui.Label({"Text": "Tracks", "Weight": 0}),
        ui.SpinBox({"ID": "Layers", "Minimum": 1, "Maximum": 8, "Value": 2, "Weight": 0})),
    row("Cut every", ui.SpinBox({"ID": "Every", "Minimum": 1, "Maximum": 64, "Value": 8, "Weight": 0}),
        ui.Label({"Text": "beats, or by", "Weight": 0}),
        ui.ComboBox({"ID": "MediaMode", "Weight": 0}),
        ui.Label({"Text": "", "Weight": 1})),
    row("Pictures", check("KenBurns", "Slow zoom/pan", True), check("Shuffle", "Shuffle order")),

    heading("4. Build"),
    ui.HGroup({"Weight": 0}, [ui.Button({"ID": "Build", "Text": "Build new timeline", "MinimumSize": [0, 28]}),
                              ui.Button({"ID": "Update", "Text": "Re-time lyrics", "MinimumSize": [0, 28]})]),
    ui.HGroup({"Weight": 0}, [ui.Button({"ID": "DoMedia", "Text": "Redo media"}),
                              ui.Button({"ID": "DoBg", "Text": "Redo background"}),
                              ui.Button({"ID": "DoBeats", "Text": "Redo beat markers"})]),
    heading("Log"),
    ui.TextEdit({"ID": "Log", "ReadOnly": True, "Weight": 0.25, "MinimumSize": [0, 80]}),
]))
itm = win.GetItems()
pool_titles = []
CHOICES = {"BeatMarkers": ["bars", "beats", "none"], "MediaMode": ["beats", "sections", "even"]}
for wid, items in CHOICES.items():
    for t in items:
        itm[wid].AddItem(t)


def log(msg):
    itm["Log"].Append(str(msg))
    print("[LyricVid]", msg)


def show_status(f=None):
    try:
        itm["Status"].PlainText = status_text(f if f is not None else current_folder())
    except Exception as e:
        itm["Status"].PlainText = f"(couldn't read the project: {e})"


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
                     ("media", "Media"), ("kenburns", "KenBurns"), ("shuffle", "Shuffle")):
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
    if pnl.get("template"):
        select_template(pnl["template"])
    itm["Vertical"].Checked = bool(s.get("vertical") or s.get("height", 1080) > s.get("width", 1920))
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


@guarded
def on_create():
    url, text = itm["Url"].Text.strip(), itm["Lyrics"].PlainText
    if not url or not text.strip():
        raise RuntimeError("Paste a YouTube Music URL and the lyrics first.")
    log("working... (Resolve may look frozen while the song downloads)")
    settings = {"width": 1080, "height": 1920, "vertical": True} if itm["Vertical"].Checked else {}
    f = LV.create_project(url, text, PROJECTS, settings=settings, log=log)
    recall(str(f))
    remember_folder(str(f))
    log(f"project ready: {f}\nCheck timing in sync.html if needed, then Build.")


def on_browse(ev=None):
    d = fu.RequestDir(PROJECTS)
    if d:
        recall(str(d).rstrip("\\/"))


def on_folder_done(ev=None):
    f = current_folder()
    if f:
        recall(f)
    else:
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


def on_close(ev):
    disp.ExitLoop()


win.On.LyricVidWin.Close = on_close
win.On.Create.Clicked = lambda ev: on_create()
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

for n in installed_template_names():
    itm["Style"].AddItem(n)
refresh()
start = guess_folder()
if start:
    recall(start)
else:
    show_status(None)
win.Show()
disp.RunLoop()
win.Hide()
