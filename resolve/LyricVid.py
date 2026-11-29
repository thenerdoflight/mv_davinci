# LyricVid panel for DaVinci Resolve (Workspace > Scripts > LyricVid)
# Installed by:  python lyricvid_templates.py install
#
# Builds a lyric-video timeline inside Resolve:
#   V1 Background | V2..Vn Media layers | top track "Lyrics" (one animated title per line)
#   A1 the song, timeline markers at each section.
# "Update lyrics" re-times only the Lyrics track, so pictures/videos you already added stay put.
import os
import sys
import traceback

LYRICVID_HOME = r"__LYRICVID_HOME__"
if LYRICVID_HOME not in sys.path:
    sys.path.insert(0, LYRICVID_HOME)

import lyricvid as LV  # noqa: E402

LYRIC_TRACK = "Lyrics"
MARKER_COLOR = "Sky"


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


def all_pool_clips(folder=None):
    folder = folder or project().GetMediaPool().GetRootFolder()
    for c in folder.GetClipList() or []:
        yield c
    for sub in folder.GetSubFolderList() or []:
        yield from all_pool_clips(sub)


def title_templates():
    """Fusion titles sitting in the Media Pool (the AppendToTimeline route needs one)."""
    out = []
    for c in all_pool_clips():
        try:
            typ = (c.GetClipProperty("Type") or "")
        except Exception:
            typ = ""
        if "title" in typ.lower() or "fusion" in typ.lower() or "generator" in typ.lower():
            out.append(c)
    out.sort(key=lambda c: (not c.GetName().startswith("LyricVid"), c.GetName()))
    return out


def installed_template_names():
    d = os.path.join(LYRICVID_HOME, "templates")
    try:
        return sorted(f[:-8] for f in os.listdir(d) if f.endswith(".setting"))
    except OSError:
        return []


def template_from_effects(name):
    """Try to get a Media Pool item for an installed title without the user dragging it in."""
    p = project()
    mp = p.GetMediaPool()
    keep = p.GetCurrentTimeline()
    tmp = mp.CreateEmptyTimeline("_lyricvid_tmp")
    if not tmp:
        return None
    p.SetCurrentTimeline(tmp)
    mpi = None
    try:
        item = tmp.InsertFusionTitleIntoTimeline(name)
        mpi = item.GetMediaPoolItem() if item else None
    finally:
        if keep:
            p.SetCurrentTimeline(keep)
        mp.DeleteTimelines([tmp])
    return mpi


# --------------------------------------------------------------------------- timeline building

def fps_of(tl):
    try:
        return float(tl.GetSetting("timelineFrameRate"))
    except Exception:
        return 30.0


def wrap(text, limit):
    if limit <= 0 or len(text) <= limit or "\n" in text:
        return text
    mid = len(text) // 2
    left, right = text.rfind(" ", 0, mid + 1), text.find(" ", mid)
    cut = left if (right == -1 or (left != -1 and mid - left <= right - mid)) else right
    return text if cut <= 0 else text[:cut] + "\n" + text[cut + 1:]


def set_clip_text(item, text):
    comp = item.GetFusionCompByIndex(1)
    if not comp:
        return False
    followers = list((comp.GetToolList(False, "StyledTextFollower") or {}).values())
    if followers:
        for f in followers:
            f.SetInput("Text", text)
        return True
    tps = list((comp.GetToolList(False, "TextPlus") or {}).values())
    for t in tps:
        t.SetInput("StyledText", text)
    return bool(tps)


def find_track(tl, name):
    for k in range(1, tl.GetTrackCount("video") + 1):
        if tl.GetTrackName("video", k) == name:
            return k
    return None


def place_lyrics(tl, template, song, settings, opts, log):
    track = find_track(tl, LYRIC_TRACK)
    if track is None:
        tl.AddTrack("video")
        track = tl.GetTrackCount("video")
        tl.SetTrackName("video", track, LYRIC_TRACK)
    old = tl.GetItemListInTrack("video", track) or []
    if old:
        tl.DeleteClips(old, False)
    tl.DeleteMarkersByColor(MARKER_COLOR)

    fps, t0 = fps_of(tl), tl.GetStartFrame()
    events = LV.timed_events(song, settings)
    mp = project().GetMediaPool()
    placed = 0
    for n, (a, b, text) in enumerate(events, 1):
        fa, fb = int(round(a * fps)), int(round(b * fps))
        if fb - fa < 2:
            continue
        shown = text.upper() if opts["upper"] else text
        shown = wrap(shown, opts["wrap"])
        items = mp.AppendToTimeline([{"mediaPoolItem": template, "startFrame": 0, "endFrame": fb - fa - 1,
                                      "trackIndex": track, "recordFrame": t0 + fa}])
        if not items:
            log(f"could not place line {n}")
            continue
        it = items[0]
        set_clip_text(it, shown)
        try:
            it.SetName(f"{n:03d} {text[:40]}")
        except Exception:
            pass
        placed += 1
        if n % 10 == 0:
            log(f"placed {n}/{len(events)} lines...")
    for t, label in LV.section_markers(song):
        tl.AddMarker(int(round(t * fps)), MARKER_COLOR, label, "", 1)
    return placed


def build_timeline(folder, template, opts, log):
    song, settings, audio = LV.load_project(folder)
    p = project()
    mp = p.GetMediaPool()
    root = mp.GetRootFolder()
    name = f"{song.artist} - {song.title}".strip(" -") or "Lyric Video"
    mp.SetCurrentFolder(mp.AddSubFolder(root, f"LyricVid - {name}") or root)
    clips = mp.ImportMedia([str(audio)])
    if not clips:
        raise RuntimeError(f"Resolve could not import {audio}")
    song_clip = clips[0]

    tl = mp.CreateEmptyTimeline(f"{name} (lyric video)")
    if not tl:
        tl = mp.CreateEmptyTimeline(f"{name} (lyric video {os.getpid()})")
    p.SetCurrentTimeline(tl)
    tl.SetSetting("useCustomSettings", "1")
    tl.SetSetting("timelineResolutionWidth", str(settings["width"]))
    tl.SetSetting("timelineResolutionHeight", str(settings["height"]))
    if not tl.SetSetting("timelineFrameRate", str(settings["fps"])):
        log(f"note: kept the project's frame rate ({tl.GetSetting('timelineFrameRate')} fps)")

    layers = int(opts["layers"])
    while tl.GetTrackCount("video") < layers + 1:
        tl.AddTrack("video")
    tl.SetTrackName("video", 1, "Background")
    for k in range(2, layers + 2):
        tl.SetTrackName("video", k, f"Media {k - 1}")
    tl.SetTrackName("audio", 1, "Song")

    fps = fps_of(tl)
    mp.AppendToTimeline([{"mediaPoolItem": song_clip, "startFrame": 0,
                          "endFrame": int(song.duration * fps) - 1, "mediaType": 2,
                          "trackIndex": 1, "recordFrame": tl.GetStartFrame()}])
    n = place_lyrics(tl, template, song, settings, opts, log)
    log(f"Done: timeline '{tl.GetName()}' with {n} lyric clips.")


def update_timeline(folder, template, opts, log):
    tl = project().GetCurrentTimeline()
    if not tl or find_track(tl, LYRIC_TRACK) is None:
        raise RuntimeError("Open the lyric-video timeline first (it needs a track named 'Lyrics').")
    song, settings, _ = LV.load_project(folder)
    n = place_lyrics(tl, template, song, settings, opts, log)
    log(f"Updated {n} lyric clips on '{tl.GetName()}'. Your other tracks were not touched.")


# --------------------------------------------------------------------------- UI

ui = fu.UIManager
disp = bmd.UIDispatcher(ui)
W = 560

win = disp.AddWindow({"ID": "LyricVidWin", "WindowTitle": "LyricVid", "Geometry": [200, 120, W, 700]}, ui.VGroup([
    ui.Label({"Text": "<b>1. Song</b> - new from a link, or open an existing LyricVid folder", "Weight": 0}),
    ui.HGroup({"Weight": 0}, [ui.Label({"Text": "YouTube Music URL", "Weight": 0.25}),
                              ui.LineEdit({"ID": "Url", "Weight": 0.75})]),
    ui.Label({"Text": "Lyrics (one line per lyric; [Chorus] / blank lines become markers)", "Weight": 0}),
    ui.TextEdit({"ID": "Lyrics", "Weight": 1}),
    ui.HGroup({"Weight": 0}, [ui.Button({"ID": "Create", "Text": "Download && time lyrics"})]),
    ui.HGroup({"Weight": 0}, [ui.Label({"Text": "Project folder", "Weight": 0.25}),
                              ui.LineEdit({"ID": "Folder", "Weight": 0.6}),
                              ui.Button({"ID": "Browse", "Text": "Browse...", "Weight": 0.15})]),
    ui.Label({"Text": "<b>2. Look</b> - the title used for every lyric", "Weight": 0}),
    ui.HGroup({"Weight": 0}, [ui.Label({"Text": "Installed style", "Weight": 0.25}),
                              ui.ComboBox({"ID": "Style", "Weight": 0.55}),
                              ui.Button({"ID": "UseStyle", "Text": "Use", "Weight": 0.2})]),
    ui.HGroup({"Weight": 0}, [ui.Label({"Text": "Media Pool title", "Weight": 0.25}),
                              ui.ComboBox({"ID": "Template", "Weight": 0.55}),
                              ui.Button({"ID": "Refresh", "Text": "Refresh", "Weight": 0.2})]),
    ui.Label({"ID": "Hint", "WordWrap": True, "Weight": 0, "Text":
              "Any Fusion title in the Media Pool works, including one you styled yourself. "
              "If 'Use' can't add a style automatically, drag it from Effects > Titles > LyricVid "
              "into the Media Pool once, then press Refresh."}),
    ui.HGroup({"Weight": 0}, [
        ui.CheckBox({"ID": "Upper", "Text": "UPPERCASE"}),
        ui.Label({"Text": "Wrap after", "Weight": 0}), ui.SpinBox({"ID": "Wrap", "Minimum": 0, "Maximum": 200, "Value": 32}),
        ui.Label({"Text": "chars   Media layers", "Weight": 0}), ui.SpinBox({"ID": "Layers", "Minimum": 0, "Maximum": 8, "Value": 2})]),
    ui.Label({"Text": "<b>3. Build</b>", "Weight": 0}),
    ui.HGroup({"Weight": 0}, [ui.Button({"ID": "Build", "Text": "Build new timeline"}),
                              ui.Button({"ID": "Update", "Text": "Update lyrics in current timeline"})]),
    ui.TextEdit({"ID": "Log", "ReadOnly": True, "Weight": 0.6}),
]))
itm = win.GetItems()
pool_titles = []


def log(msg):
    itm["Log"].Append(str(msg))
    print("[LyricVid]", msg)


def refresh(ev=None):
    global pool_titles
    pool_titles = title_templates()
    itm["Template"].Clear()
    for c in pool_titles:
        itm["Template"].AddItem(c.GetName())
    if not pool_titles:
        itm["Template"].AddItem("(no titles in the Media Pool yet)")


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
    if mpi:
        log("  done.")
    else:
        log("  Resolve didn't allow that from a script. Drag it from Effects > Titles > LyricVid "
            "into the Media Pool, then press Refresh.")
    refresh()


def selected_template():
    i = itm["Template"].CurrentIndex
    if 0 <= i < len(pool_titles):
        return pool_titles[i]
    raise RuntimeError("Pick a title in 'Media Pool title' first (see the hint above it).")


def opts():
    return {"upper": itm["Upper"].Checked, "wrap": itm["Wrap"].Value, "layers": itm["Layers"].Value}


def folder():
    f = itm["Folder"].Text.strip().strip('"')
    if not f or not os.path.isfile(os.path.join(f, "project.json")):
        raise RuntimeError("Choose a LyricVid project folder (one with project.json), or create one above.")
    return f


def guarded(fn):
    def run(ev=None):
        try:
            fn()
        except Exception as e:
            log(f"ERROR: {e}")
            print(traceback.format_exc())
    return run


@guarded
def on_create():
    url, text = itm["Url"].Text.strip(), itm["Lyrics"].PlainText
    if not url or not text.strip():
        raise RuntimeError("Paste a YouTube Music URL and the lyrics first.")
    log("working... (Resolve may look frozen while the song downloads)")
    out = os.path.join(LYRICVID_HOME, "projects")
    f = LV.create_project(url, text, out, log=log)
    itm["Folder"].Text = str(f)
    log(f"project ready: {f}\nCheck timing in sync.html if needed, then Build.")


def on_browse(ev=None):
    d = fu.RequestDir(os.path.join(LYRICVID_HOME, "projects"))
    if d:
        itm["Folder"].Text = str(d)


@guarded
def on_build():
    build_timeline(folder(), selected_template(), opts(), log)


@guarded
def on_update():
    update_timeline(folder(), selected_template(), opts(), log)


def on_close(ev):
    disp.ExitLoop()


win.On.LyricVidWin.Close = on_close
win.On.Create.Clicked = lambda ev: on_create()
win.On.Browse.Clicked = on_browse
win.On.Refresh.Clicked = refresh
win.On.UseStyle.Clicked = use_style
win.On.Build.Clicked = lambda ev: on_build()
win.On.Update.Clicked = lambda ev: on_update()

for n in installed_template_names():
    itm["Style"].AddItem(n)
refresh()
win.Show()
disp.RunLoop()
win.Hide()
