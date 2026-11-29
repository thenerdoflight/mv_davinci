#!/usr/bin/env python3
"""
lyricvid - scaffold a DaVinci Resolve lyric video from a YouTube Music URL + lyrics.

  python lyricvid.py new "https://music.youtube.com/watch?v=..." lyrics.txt
  python lyricvid.py build projects/my-song          # after editing lyrics.lrc

Produces a project folder with:
  song.wav            audio (48 kHz stereo, Resolve-friendly)
  lyrics.lrc          editable timing file  <-- the source of truth, edit this
  sync.html           tap-to-sync page (open in a browser, fix timing by ear)
  <name>.fcpxml       import into Resolve: File > Import > Timeline
  <name>.srt          alternative: import as a subtitle track
  project.json        settings (fps, resolution, font, ...) used by `build`
  media/              drop your pictures / clips here
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional
from xml.sax.saxutils import escape, quoteattr

HERE = Path(__file__).resolve().parent

FPS_CHOICES = {
    "23.976": (24000, 1001), "24": (24, 1), "25": (25, 1),
    "29.97": (30000, 1001), "30": (30, 1), "50": (50, 1),
    "59.94": (60000, 1001), "60": (60, 1),
}

DEFAULT_SETTINGS = {
    "fps": "30",
    "width": 1920,
    "height": 1080,
    "font": "Arial",
    "font_size": 80,
    "font_color": "1 1 1 1",       # r g b a, 0..1
    "media_layers": 2,             # empty video tracks between background and lyrics
    "max_line_seconds": 8.0,       # a lyric never stays up longer than this
    "min_line_seconds": 0.5,
}


# --------------------------------------------------------------------------- model

@dataclass
class Line:
    text: str                       # "" means "break": lyrics off-screen from here
    t: Optional[float] = None       # start time, seconds
    section: Optional[str] = None   # e.g. "Chorus" -> becomes a marker


@dataclass
class Song:
    title: str = "Untitled"
    artist: str = ""
    duration: float = 0.0
    lines: List[Line] = field(default_factory=list)


# --------------------------------------------------------------------------- text / LRC

TS_RE = re.compile(r"\[(\d{1,3}):(\d{1,2}(?:[.:]\d{1,3})?)\]")
META_RE = re.compile(r"^\[(ti|ar|al|by|offset|length|re|ve|au):(.*)\]\s*$", re.I)
SECTION_RE = re.compile(r"^\s*[\[(]([^\]\)]{1,40})[\])]\s*$")   # [Chorus] or (Verse 2)


def parse_ts(m: re.Match) -> float:
    return int(m.group(1)) * 60 + float(m.group(2).replace(":", "."))


def fmt_ts(t: float) -> str:
    t = max(0.0, t)
    m, s = divmod(t, 60)
    return f"[{int(m):02d}:{s:05.2f}]"


def parse_lyrics(text: str) -> tuple[List[Line], dict]:
    """Parse plain lyrics or LRC. Returns lines and LRC metadata (ti/ar/...)."""
    lines: List[Line] = []
    meta: dict = {}
    pending_section: Optional[str] = None
    stanza = 1
    saw_blank = False
    for raw in text.splitlines():
        s = raw.strip()
        mm = META_RE.match(s)
        if mm:
            meta[mm.group(1).lower()] = mm.group(2).strip()
            continue
        if not s:
            saw_blank = True
            continue
        if s.startswith(";") or s.startswith("#"):
            pending_section = s.lstrip(";#").strip() or None
            continue
        stamps = []
        while True:
            m = TS_RE.match(s)
            if not m:
                break
            stamps.append(parse_ts(m))
            s = s[m.end():].strip()
        if not stamps:
            sm = SECTION_RE.match(s)
            if sm:
                pending_section = sm.group(1).strip()
                continue
        if not stamps and not s:
            continue
        section = pending_section
        if section is None and saw_blank and lines and s:
            stanza += 1
            section = f"Stanza {stanza}"
        if not stamps:
            stamps = [None]
        for t in stamps:
            lines.append(Line(text=s, t=t, section=section))
            section = None
        pending_section = None
        saw_blank = False
    if lines and all(l.t is not None for l in lines):
        lines.sort(key=lambda l: l.t)
    if lines and lines[0].section is None and lines[0].text:
        lines[0].section = "Start"
    return lines, meta


def to_lrc(song: Song) -> str:
    out = [f"[ti:{song.title}]", f"[ar:{song.artist}]",
           "; Edit times below, then run:  python lyricvid.py build <this folder>",
           "; A timestamp with no text = lyrics leave the screen (instrumental break).",
           "; Lines starting with ';' are section names -> markers in Resolve.", ""]
    for l in song.lines:
        if l.section:
            out.append("")
            out.append(f"; {l.section}")
        out.append(f"{fmt_ts(l.t or 0)}{l.text}")
    return "\n".join(out) + "\n"


def norm(s: str) -> str:
    s = s.lower().replace("’", "'")
    s = re.sub(r"[^a-z0-9' ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


# --------------------------------------------------------------------------- timing sources

def lrclib_lookup(title: str, artist: str, duration: float) -> Optional[str]:
    """Synced lyrics from lrclib.net (free, no key). Only title/artist are sent."""
    headers = {"User-Agent": "lyricvid/0.1 (+https://lrclib.net)"}

    def get(url):
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read().decode("utf-8"))

    base = "https://lrclib.net/api"
    try:
        q = {"track_name": title, "artist_name": artist}
        if duration:
            q["duration"] = str(round(duration))
        d = get(f"{base}/get?{urllib.parse.urlencode(q)}")
        if d.get("syncedLyrics"):
            return d["syncedLyrics"]
    except Exception:
        pass
    try:
        results = get(f"{base}/search?{urllib.parse.urlencode({'q': f'{artist} {title}'.strip()})}")
        results = [r for r in results if r.get("syncedLyrics")]
        if duration:
            results.sort(key=lambda r: abs((r.get("duration") or 0) - duration))
        if results:
            return results[0]["syncedLyrics"]
    except Exception as e:
        print(f"  lrclib lookup failed: {e}")
    return None


def align_to_reference(user: List[Line], ref: List[Line]) -> int:
    """Copy times from ref (timed LRC) onto user's lines by fuzzy sequence alignment.
    Returns number of matched lines. Keeps the user's text and sections."""
    ref_txt = [l for l in ref if l.text]
    a = [norm(l.text) for l in user]
    b = [norm(l.text) for l in ref_txt]
    n, m = len(a), len(b)
    GAP = -0.15
    sim = [[0.0] * m for _ in range(n)]
    for i in range(n):
        for j in range(m):
            r = difflib.SequenceMatcher(None, a[i], b[j]).ratio()
            sim[i][j] = r if r >= 0.55 else -1.0
    S = [[0.0] * (m + 1) for _ in range(n + 1)]
    for i in range(1, n + 1):
        S[i][0] = S[i - 1][0] + GAP
    for j in range(1, m + 1):
        S[0][j] = S[0][j - 1] + GAP
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            S[i][j] = max(S[i - 1][j - 1] + sim[i - 1][j - 1], S[i - 1][j] + GAP, S[i][j - 1] + GAP)
    i, j, matched = n, m, 0
    while i > 0 and j > 0:
        if S[i][j] == S[i - 1][j - 1] + sim[i - 1][j - 1] and sim[i - 1][j - 1] > 0:
            user[i - 1].t = ref_txt[j - 1].t
            matched += 1
            i, j = i - 1, j - 1
        elif S[i][j] == S[i - 1][j] + GAP:
            i -= 1
        else:
            j -= 1
    return matched


def reference_breaks(ref: List[Line]) -> List[Line]:
    """Instrumental breaks (empty timed lines) in a reference LRC."""
    return [Line(text="", t=l.t) for l in ref if not l.text and l.t is not None]


def whisper_align(user: List[Line], audio: Path) -> bool:
    """Optional: forced alignment with stable-ts (pip install stable-ts). Experimental."""
    try:
        import stable_whisper  # type: ignore
    except ImportError:
        return False
    print("  aligning with Whisper (stable-ts)... this can take a few minutes")
    model = stable_whisper.load_model("base")
    text = "\n".join(l.text for l in user)
    result = model.align(str(audio), text, language="en")
    words = [w for w in result.all_words()]
    wi = 0
    for l in user:
        n = len(l.text.split())
        if wi < len(words):
            l.t = float(words[wi].start)
        wi += n
    return True


def spread_evenly(user: List[Line], duration: float) -> None:
    d = duration or 180.0
    start, end = d * 0.05, d * 0.92
    weights = [len(l.text.split()) + 2 for l in user]
    total = sum(weights) or 1
    t = start
    for l, w in zip(user, weights):
        l.t = t
        t += (end - start) * w / total


def fill_missing_times(lines: List[Line], duration: float) -> None:
    """Interpolate lines that have no time between their timed neighbours."""
    idx = [i for i, l in enumerate(lines) if l.t is not None]
    if not idx:
        return
    for k in range(idx[0] - 1, -1, -1):
        lines[k].t = max(0.0, lines[k + 1].t - 2.5)
    for k in range(idx[-1] + 1, len(lines)):
        lines[k].t = min(duration or 1e9, lines[k - 1].t + 3.0)
    for a, b in zip(idx, idx[1:]):
        gap = b - a
        for k in range(a + 1, b):
            lines[k].t = lines[a].t + (lines[b].t - lines[a].t) * (k - a) / gap


# --------------------------------------------------------------------------- audio

def download_audio(url: str, folder: Path) -> tuple[Path, dict]:
    try:
        import yt_dlp  # type: ignore
    except ImportError:
        raise LyricVidError("yt-dlp is not installed. Run:  pip install -r requirements.txt")
    opts = {"format": "bestaudio/best", "outtmpl": str(folder / "source.%(ext)s"),
            "noplaylist": True, "quiet": True, "no_warnings": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        src = Path(ydl.prepare_filename(info))
    return src, info


def to_wav(src: Path, dst: Path) -> None:
    if not shutil.which("ffmpeg"):
        raise LyricVidError("ffmpeg not found on PATH. Install it from https://ffmpeg.org/")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(src),
                    "-vn", "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(dst)], check=True)


def wav_info(path: Path) -> tuple[float, int, int]:
    with wave.open(str(path), "rb") as w:
        return w.getnframes() / w.getframerate(), w.getframerate(), w.getnchannels()


def meta_from_info(info: dict) -> tuple[str, str]:
    title = info.get("track") or info.get("title") or "Untitled"
    artist = info.get("artist") or (info.get("artists") or [None])[0] or info.get("creator") or ""
    if not artist:
        artist = re.sub(r"\s*-\s*Topic$", "", info.get("uploader") or info.get("channel") or "")
    if not info.get("track") and " - " in title:
        a, t = title.split(" - ", 1)
        artist, title = artist or a, t
    artist = artist.split(",")[0].strip()
    title = re.sub(r"\s*[\(\[](official|lyric|audio|video|visualizer)[^\)\]]*[\)\]]", "", title, flags=re.I).strip()
    return title, artist


# --------------------------------------------------------------------------- exporters

class Clock:
    def __init__(self, fps_key: str):
        if fps_key not in FPS_CHOICES:
            raise LyricVidError(f"fps must be one of {', '.join(FPS_CHOICES)}")
        self.num, self.den = FPS_CHOICES[fps_key]

    def frames(self, seconds: float) -> int:
        return int(round(seconds * self.num / self.den))

    def ts(self, frames: int) -> str:
        return "0s" if frames == 0 else f"{frames * self.den}/{self.num}s"

    def frame_dur(self) -> str:
        return f"{self.den}/{self.num}s"


def timed_events(song: Song, s: dict) -> List[tuple]:
    """(start, end, text) for every visible lyric; ends at next timestamp or the cap."""
    lines = sorted([l for l in song.lines if l.t is not None], key=lambda l: l.t)
    ev = []
    for i, l in enumerate(lines):
        if not l.text:
            continue
        nxt = lines[i + 1].t if i + 1 < len(lines) else (song.duration or l.t + s["max_line_seconds"])
        end = min(nxt, l.t + s["max_line_seconds"])
        if song.duration:
            end = min(end, song.duration)
        if end - l.t < s["min_line_seconds"]:
            end = l.t + s["min_line_seconds"]
        ev.append((l.t, end, l.text))
    return ev


def section_markers(song: Song) -> List[tuple]:
    return [(l.t, l.section) for l in song.lines if l.section and l.t is not None]


def write_srt(song: Song, s: dict, path: Path) -> None:
    def ts(t):
        ms = int(round(t * 1000))
        h, ms = divmod(ms, 3600000)
        m, ms = divmod(ms, 60000)
        sec, ms = divmod(ms, 1000)
        return f"{h:02d}:{m:02d}:{sec:02d},{ms:03d}"
    out = []
    for n, (a, b, text) in enumerate(timed_events(song, s), 1):
        out += [str(n), f"{ts(a)} --> {ts(b)}", text, ""]
    path.write_text("\n".join(out), encoding="utf-8")


def write_fcpxml(song: Song, s: dict, audio: Path, path: Path) -> None:
    clk = Clock(s["fps"])
    dur_sec, rate, channels = wav_info(audio)
    total = max(clk.frames(dur_sec), 1)
    T = clk.ts
    name = f"{song.artist} - {song.title}" if song.artist else song.title
    lyric_lane = int(s["media_layers"]) + 1

    x = ['<?xml version="1.0" encoding="UTF-8"?>', "<!DOCTYPE fcpxml>", '<fcpxml version="1.9">', "  <resources>",
         f'    <format id="r1" frameDuration="{clk.frame_dur()}" width="{s["width"]}" height="{s["height"]}" colorSpace="1-1-1 (Rec. 709)"/>',
         f'    <asset id="r2" name={quoteattr(audio.name)} start="0s" duration="{T(total)}" hasAudio="1" '
         f'audioSources="1" audioChannels="{channels}" audioRate="{rate}">',
         f'      <media-rep kind="original-media" src={quoteattr(audio.resolve().as_uri())}/>',
         "    </asset>",
         '    <effect id="r3" name="Basic Title" uid=".../Titles.localized/Bumper:Opener.localized/Basic Title.localized/Basic Title.moti"/>',
         "  </resources>",
         "  <library>",
         f"    <event name={quoteattr('Lyric Video')}>",
         f"      <project name={quoteattr(name + ' (lyric video)')}>",
         f'        <sequence format="r1" duration="{T(total)}" tcStart="0s" tcFormat="NDF" audioLayout="stereo" audioRate="48k">',
         "          <spine>",
         f'            <gap name="V1 Background" offset="0s" start="0s" duration="{T(total)}">']

    # audio on A1, with section markers so you can snap media to song parts
    x.append(f'              <asset-clip ref="r2" lane="-1" name={quoteattr(audio.stem)} offset="0s" start="0s" '
             f'duration="{T(total)}" audioRole="music">')
    for t, label in section_markers(song):
        f = min(clk.frames(t), total - 1)
        x.append(f'                <marker start="{T(f)}" duration="{clk.frame_dur()}" value={quoteattr(label)}/>')
    x.append("              </asset-clip>")

    # empty media layers (V2, V3...): transparent placeholder titles you overwrite with pictures/videos
    for k in range(1, lyric_lane):
        x.append(f'              <title ref="r3" lane="{k}" name={quoteattr(f"MEDIA LAYER {k} (replace me)")} '
                 f'offset="0s" start="0s" duration="{T(total)}">')
        x.append(f'                <text><text-style ref="ph{k}"> </text-style></text>')
        x.append(f'                <text-style-def id="ph{k}"><text-style font={quoteattr(s["font"])} fontSize="10" fontColor="0 0 0 0"/></text-style-def>')
        x.append("              </title>")

    # lyric titles on the top track
    for n, (a, b, text) in enumerate(timed_events(song, s), 1):
        fa, fb = clk.frames(a), clk.frames(b)
        if fa >= total:
            continue
        fb = min(max(fb, fa + 1), total)
        x.append(f'              <title ref="r3" lane="{lyric_lane}" name={quoteattr(f"{n:03d} {text[:40]}")} '
                 f'offset="{T(fa)}" start="0s" duration="{T(fb - fa)}">')
        x.append(f'                <text><text-style ref="ts{n}">{escape(text)}</text-style></text>')
        x.append(f'                <text-style-def id="ts{n}"><text-style font={quoteattr(s["font"])} '
                 f'fontSize="{s["font_size"]}" fontColor="{s["font_color"]}" alignment="center"/></text-style-def>')
        x.append("              </title>")

    x += ["            </gap>", "          </spine>", "        </sequence>", "      </project>",
          "    </event>", "  </library>", "</fcpxml>"]
    path.write_text("\n".join(x) + "\n", encoding="utf-8")


def write_sync_page(song: Song, audio: Path, folder: Path) -> None:
    tpl = (HERE / "sync_template.html").read_text(encoding="utf-8")
    data = {"title": song.title, "artist": song.artist, "audio": audio.name,
            "lines": [{"text": l.text, "t": l.t, "section": l.section} for l in song.lines]}
    blob = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    (folder / "sync.html").write_text(tpl.replace("__DATA__", blob), encoding="utf-8")


# --------------------------------------------------------------------------- project

def slugify(s: str) -> str:
    s = re.sub(r"[^\w\s-]", "", s, flags=re.U).strip().lower()
    return re.sub(r"[\s_-]+", "-", s)[:60] or "song"


class LyricVidError(Exception):
    pass


def load_project(folder: Path) -> tuple:
    """Read a project folder -> (song, settings, audio_path). Used by `build` and the Resolve panel."""
    folder = Path(folder)
    proj = json.loads((folder / "project.json").read_text(encoding="utf-8"))
    s = {**DEFAULT_SETTINGS, **proj.get("settings", {})}
    lines, meta = parse_lyrics((folder / "lyrics.lrc").read_text(encoding="utf-8"))
    audio = folder / proj["audio"]
    dur, _, _ = wav_info(audio)
    song = Song(title=meta.get("ti") or proj["title"], artist=meta.get("ar") or proj["artist"],
                duration=dur, lines=lines)
    fill_missing_times(song.lines, dur)
    return song, s, audio


def export_all(folder: Path, log=print) -> None:
    song, s, audio = load_project(folder)
    base = slugify(f"{song.artist} {song.title}")
    write_fcpxml(song, s, audio, folder / f"{base}.fcpxml")
    write_srt(song, s, folder / f"{base}.srt")
    write_sync_page(song, audio, folder)
    log(f"  wrote {base}.fcpxml, {base}.srt, sync.html  ({len(timed_events(song, s))} lyric clips)")


def create_project(url: str, lyrics_text: str, out_root, audio_file=None, title=None, artist=None,
                   timing: str = "auto", settings: Optional[dict] = None, log=print) -> Path:
    """Download (or take) the audio, time the lyrics, write a project folder. Returns the folder."""
    out_root = Path(out_root)
    out_root.mkdir(parents=True, exist_ok=True)
    lines, _ = parse_lyrics(lyrics_text)
    if not lines:
        raise LyricVidError("No lyric lines found.")
    tmp = out_root / "_incoming"
    tmp.mkdir(exist_ok=True)

    info: dict = {}
    if audio_file:
        src = Path(audio_file)
    else:
        log("  downloading audio...")
        src, info = download_audio(url, tmp)
    t0, a0 = meta_from_info(info) if info else (src.stem, "")
    title, artist = title or t0, artist or a0

    folder = out_root / slugify(f"{artist} {title}")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "media").mkdir(exist_ok=True)
    audio = folder / "song.wav"
    log(f"  converting audio -> {audio}")
    to_wav(src, audio)
    if not audio_file:
        src.unlink(missing_ok=True)
    shutil.rmtree(tmp, ignore_errors=True)
    duration, _, _ = wav_info(audio)
    (folder / "lyrics_original.txt").write_text(lyrics_text, encoding="utf-8")

    source = "your file"
    if not (all(l.t is not None for l in lines) and timing == "auto"):
        for l in lines:
            l.t = None
        done = False
        breaks: List[Line] = []
        if timing in ("auto", "lrclib"):
            log(f"  looking up synced lyrics for '{artist} - {title}' on lrclib.net ...")
            ref_txt = lrclib_lookup(title, artist, duration)
            if ref_txt:
                ref, _ = parse_lyrics(ref_txt)
                matched = align_to_reference(lines, ref)
                log(f"  matched {matched}/{len(lines)} lines to lrclib timing")
                done = matched >= max(3, len(lines) // 4)
                if done:
                    source = "lrclib.net"
                    breaks = reference_breaks(ref)
                else:
                    for l in lines:
                        l.t = None
            else:
                log("  no synced lyrics found on lrclib.net")
        if not done and timing in ("auto", "whisper"):
            done = whisper_align(lines, audio)
            source = "whisper"
        if not done:
            spread_evenly(lines, duration)
            source = "even spacing (rough! use sync.html)"
        fill_missing_times(lines, duration)
        lines = sorted(lines + breaks, key=lambda l: l.t)

    song = Song(title=title, artist=artist, duration=duration, lines=lines)
    proj = {"title": title, "artist": artist, "url": url, "audio": audio.name,
            "timing_source": source, "settings": {**DEFAULT_SETTINGS, **(settings or {})}}
    (folder / "project.json").write_text(json.dumps(proj, indent=2, ensure_ascii=False), encoding="utf-8")
    (folder / "lyrics.lrc").write_text(to_lrc(song), encoding="utf-8")
    log(f"  timing source: {source}")
    export_all(folder, log)
    return folder


def cmd_new(args) -> None:
    settings = {"fps": args.fps, "font": args.font, "font_size": args.font_size,
                "media_layers": args.media_layers}
    if args.res:
        w, h = args.res.lower().split("x")
        settings.update({"width": int(w), "height": int(h)})
    folder = create_project(args.url, Path(args.lyrics).read_text(encoding="utf-8-sig"), args.out,
                            audio_file=args.audio, title=args.title, artist=args.artist,
                            timing=args.timing, settings=settings)
    print(f"\nDone -> {folder.resolve()}\n"
          f"  1. Check timing: open sync.html in a browser (or edit lyrics.lrc), then run\n"
          f"       python lyricvid.py build \"{folder}\"\n"
          f"  2. In Resolve: Workspace > Scripts > LyricVid  (or File > Import > Timeline... and pick the .fcpxml)")


def cmd_build(args) -> None:
    folder = Path(args.project)
    if args.lrc:
        shutil.copyfile(args.lrc, folder / "lyrics.lrc")
        print(f"  using timing from {args.lrc}")
    export_all(folder)


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description="Scaffold a DaVinci Resolve lyric video.")
    sub = p.add_subparsers(dest="cmd", required=True)

    n = sub.add_parser("new", help="create a project from a YouTube Music URL + lyrics file")
    n.add_argument("url", help="YouTube / YouTube Music URL (ignored if --audio is given)")
    n.add_argument("lyrics", help="text file with lyrics (plain text or .lrc)")
    n.add_argument("--out", default="projects", help="parent folder for projects (default: projects)")
    n.add_argument("--audio", help="use a local audio file instead of downloading")
    n.add_argument("--title"), n.add_argument("--artist")
    n.add_argument("--timing", choices=["auto", "lrclib", "whisper", "even"], default="auto")
    n.add_argument("--fps", default="30", choices=list(FPS_CHOICES))
    n.add_argument("--res", default="1920x1080", help="e.g. 1920x1080, 3840x2160, 1080x1920")
    n.add_argument("--font", default=DEFAULT_SETTINGS["font"])
    n.add_argument("--font-size", type=int, default=DEFAULT_SETTINGS["font_size"])
    n.add_argument("--media-layers", type=int, default=2, help="empty video tracks under the lyrics")
    n.set_defaults(func=cmd_new)

    b = sub.add_parser("build", help="regenerate the timeline files after editing lyrics.lrc")
    b.add_argument("project", help="project folder")
    b.add_argument("--lrc", help="use this .lrc (e.g. the one saved from sync.html)")
    b.set_defaults(func=cmd_build)

    args = p.parse_args(argv)
    try:
        args.func(args)
    except LyricVidError as e:
        sys.exit(f"error: {e}")


if __name__ == "__main__":
    main()
