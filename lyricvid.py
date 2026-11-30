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
  beats.json          tempo, beat and bar times (for markers and media cuts)
  cover.jpg / background.mp4   album art and a blurred background made from it
  media/              drop your pictures / clips here (see `lyricvid.py media`)

Word timing: lyrics.lrc may carry per-word times ("enhanced LRC"):
  [00:12.00]<00:12.00>Walking <00:12.45>down <00:12.80>the road
They drive the karaoke highlight. Lines without them get estimated word times.
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import wave
from dataclasses import dataclass, field
from pathlib import Path
import math
import random
from typing import List, Optional, Tuple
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
    words: Optional[List[Tuple[float, str]]] = None   # per-word start times (karaoke)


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
WORD_TS_RE = re.compile(r"<(\d{1,3}):(\d{1,2}(?:[.:]\d{1,3})?)>")
# A word can be timed in pieces ("por" + "tion", for a syllable held longer). In lyrics.lrc the pieces
# are written with no space between them: <00:12.00>por<00:12.40>tion. In memory, a piece that
# continues the word before it starts with JOIN (the Unicode word joiner, never in typed lyrics).
JOIN = "\u2060"


def words_text(words) -> str:
    """The line text a list of (time, word-or-piece) spells: pieces join without a space."""
    out = ""
    for _, w in words:
        out += w[len(JOIN):] if w.startswith(JOIN) else (" " if out else "") + w
    return out


def split_word_tags(s: str) -> tuple:
    """'<00:01.00>Hello <00:01.50>world' -> ('Hello world', [(1.0,'Hello'), (1.5,'world')])."""
    if not WORD_TS_RE.search(s):
        return s, None
    words = []
    parts = WORD_TS_RE.split(s)          # [pre, m, s, text, m, s, text, ...]
    pre = parts[0].strip()
    if pre:
        words.append((None, pre))
    prev_raw = parts[0]
    for i in range(1, len(parts), 3):
        t = int(parts[i]) * 60 + float(parts[i + 1].replace(":", "."))
        raw = parts[i + 2]
        w = raw.strip()
        if w:
            # no space between the previous piece and this tag: same word, timed in pieces
            joined = bool(words) and prev_raw.strip() != "" and not prev_raw[-1:].isspace()
            words.append((t, (JOIN + w) if joined else w))
            prev_raw = raw
    text = words_text(words)
    timed = [(t, w) for t, w in words if t is not None]
    return text, (timed if len(timed) == len(words) else None)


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
        s, words = split_word_tags(s)
        section = pending_section
        if section is None and saw_blank and lines and s:
            stanza += 1
            section = f"Stanza {stanza}"
        if not stamps:
            stamps = [None]
        for t in stamps:
            lines.append(Line(text=s, t=t, section=section, words=words if len(stamps) == 1 else None))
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
        if l.words and l.text:
            body = ""
            for t, w in l.words:
                tag = f"<{fmt_ts(t)[1:-1]}>"
                body += tag + w[len(JOIN):] if w.startswith(JOIN) else (" " if body else "") + tag + w
        else:
            body = l.text
        out.append(f"{fmt_ts(l.t or 0)}{body}")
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


# Whisper sizes the panel offers, smallest first. ".en" models only know English (a little better for it).
WHISPER_MODELS = ("tiny", "tiny.en", "base", "base.en", "small", "small.en", "medium", "medium.en",
                  "large-v3-turbo", "large-v3", "large-v2", "large-v1")
WHISPER_MB = {"tiny": 75, "base": 145, "small": 484, "medium": 1528, "large-v3-turbo": 1621,
              "large-v3": 3087, "large-v2": 3087, "large-v1": 3087}
WHISPER_USE = {"tiny": "fastest, roughest", "base": "fast; good with a vocals stem", "small": "better word placement",
               "medium": "better still, slow on a CPU", "large-v3-turbo": "close to large, much faster",
               "large-v3": "most accurate, very slow on a CPU", "large-v2": "older large", "large-v1": "oldest large"}
# Download addresses from openai-whisper (whisper._MODELS), for a Python without whisper installed,
# such as the one Resolve runs the panel in. The installed package's own list wins when it can be read.
_OAI = "https://openaipublic.azureedge.net/main/whisper/models/"
WHISPER_URLS = {
    "tiny.en": _OAI + "d3dd57d32accea0b295c96e26691aa14d8822fac7d9d27d5dc00b4ca2826dd03/tiny.en.pt",
    "tiny": _OAI + "65147644a518d12f04e32d6f3b26facc3f8dd46e5390956a9424a650c0ce22b9/tiny.pt",
    "base.en": _OAI + "25a8566e1d0c1e2231d1c762132cd20e0f96a85d16145c3a00adf5d1ac670ead/base.en.pt",
    "base": _OAI + "ed3a0b6b1c0edf879ad9b11b1af5a0e6ab5db9205f891f668f8b0e6c6326e34e/base.pt",
    "small.en": _OAI + "f953ad0fd29cacd07d5a9eda5624af0f6bcf2258be67c92b79389873d91e0872/small.en.pt",
    "small": _OAI + "9ecf779972d90ba49c06d968637d720dd632c55bbf19d441fb42bf17a411e794/small.pt",
    "medium.en": _OAI + "d7440d1dc186f76616474e0ff0b3b6b879abc9d1a4926b7adfa41db2d497ab4f/medium.en.pt",
    "medium": _OAI + "345ae4da62f9b3d59415adc60127b97c714f32e89e936602e85993674d08dcb1/medium.pt",
    "large-v1": _OAI + "e4b87e7e0bf463eb8e6956e646f1e277e901512310def2c24bf0e11bd3c28e9a/large-v1.pt",
    "large-v2": _OAI + "81f7c96c852ee8fc832187b0132e569d6c3065a3252ed18e56effd0b6a73e524/large-v2.pt",
    "large-v3": _OAI + "e5b1a55b89c1367dacf97e3e19bfd829a01529dbfdeefa8caeb59b3f1b81dadb/large-v3.pt",
    "large-v3-turbo": _OAI + "aff26ae408abcba5fbf8813c21e62b0941638c5f6eebfb145be0c9839262a19a/large-v3-turbo.pt",
}
DEMUCS_HF_REPO = "adefossez/HTDemucs"     # demucs 4.1's repo for htdemucs (read from demucs.hf when installed)
MODELS_DIR = HERE / "models"          # Whisper, demucs and voice-detection models live here, not in a per-user cache


def whisper_model_dirs() -> List[Path]:
    """Where Whisper models are looked for: the tool's models folder, then Whisper's usual cache."""
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "whisper"
    return [MODELS_DIR / "whisper", cache]


def find_whisper_model(name: str) -> Optional[Path]:
    """The file for a Whisper model already on this PC: a .pt path, or a size like 'base'."""
    p = Path(name)
    if p.suffix == ".pt":
        return p if p.is_file() else None
    for d in whisper_model_dirs():
        if (d / f"{name}.pt").is_file():
            return d / f"{name}.pt"
    return None


def use_local_models() -> None:
    """Point demucs (Hugging Face hub, else torch.hub) and Silero voice detection (torch.hub) at the
    models folder, so they download once and are found there after."""
    os.environ.setdefault("TORCH_HOME", str(MODELS_DIR / "torch"))
    os.environ.setdefault("HF_HUB_CACHE", str(MODELS_DIR / "huggingface"))


def torch_home() -> Path:
    return Path(os.environ.get("TORCH_HOME") or MODELS_DIR / "torch")


def hf_cache() -> Path:
    return Path(os.environ.get("HF_HUB_CACHE") or MODELS_DIR / "huggingface")


def demucs_hf_repo() -> str:
    """The Hugging Face repo demucs loads htdemucs from (demucs 4.1+), e.g. 'adefossez/HTDemucs'."""
    try:
        from demucs.hf import DEFAULT_NAMESPACE, hf_repo_name  # type: ignore
        return f"{DEFAULT_NAMESPACE}/{hf_repo_name('htdemucs')}"
    except Exception:
        return DEMUCS_HF_REPO


def demucs_local() -> Optional[Path]:
    for repo in dict.fromkeys((demucs_hf_repo(), DEMUCS_HF_REPO)):
        hits = sorted((hf_cache() / ("models--" + repo.replace("/", "--")) / "snapshots").glob("*/*.safetensors"))
        if hits:
            return hits[0]
    legacy = torch_home() / "hub" / "checkpoints" / demucs_source()[1]
    return legacy if legacy.is_file() else None


def demucs_source() -> Tuple[str, str]:
    """(download URL, file name) of the htdemucs model stable-ts uses, read from the installed demucs."""
    try:
        import demucs  # type: ignore
        from demucs.pretrained import ROOT_URL  # type: ignore
        root, d = "", Path(demucs.__file__).parent / "remote"
        sig = (d / "htdemucs.yaml").read_text(encoding="utf-8").split("'")[1]
        for line in (d / "files.txt").read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("root:"):                  # "root: hybrid_transformer/"
                root = line.split(":", 1)[1].strip()
            elif line.startswith(sig):
                return ROOT_URL + root + line, line
    except Exception:
        pass
    return "https://dl.fbaipublicfiles.com/demucs/hybrid_transformer/955717e8-8726e21a.th", "955717e8-8726e21a.th"


def model_catalog() -> List[dict]:
    """Every model the word timing can use: what it's for, its size, where it downloads from, and
    whether it is on this PC already. Sources come from the installed packages where possible."""
    urls = dict(WHISPER_URLS)
    try:
        import whisper  # type: ignore  (openai-whisper, installed with stable-ts)
        urls.update(whisper._MODELS)
    except Exception:
        pass
    rows = []
    for name in WHISPER_MODELS:
        base = name[:-3] if name.endswith(".en") else name
        use = WHISPER_USE.get(base, "") + (" (English only)" if name.endswith(".en") else "")
        f = find_whisper_model(name)
        rows.append({"id": name, "kind": "Whisper", "use": f"Word timing: {use}", "mb": WHISPER_MB.get(base),
                     "source": urls.get(name, "https://github.com/openai/whisper"),
                     "project": "https://github.com/openai/whisper", "license": "MIT, OpenAI", "path": f})
    url, _fname = demucs_source()
    hub = torch_home() / "hub"
    repo = demucs_hf_repo()
    rows.append({"id": "demucs", "kind": "demucs htdemucs", "use": "Separates the vocals from the song (Separate vocals)",
                 "mb": 84, "source": (f"https://huggingface.co/{repo} (falls back to {url})" if repo else url),
                 "project": "https://github.com/facebookresearch/demucs", "license": "MIT, Meta",
                 "path": demucs_local()})
    vad_dir = hub / "snakers4_silero-vad_master"
    vad_dir = vad_dir if (vad_dir / "hubconf.py").is_file() else Path("/nonexistent")
    rows.append({"id": "vad", "kind": "Silero VAD", "use": "Voice detection: keeps words out of silences",
                 "mb": 2, "source": VAD_ZIP + "  (GitHub, master branch)",
                 "project": "https://github.com/snakers4/silero-vad", "license": "MIT, Silero",
                 "path": vad_dir if vad_dir.is_dir() else None})
    return rows


VAD_ZIP = "https://codeload.github.com/snakers4/silero-vad/zip/refs/heads/master"


def fetch(url: str, dest: Path) -> None:
    """Download url to dest. Some PCs' Windows certificate store can't verify GitHub's download hosts,
    so retry with the certifi bundle (installed with requests) when the system check fails."""
    import ssl
    import urllib.error
    contexts = [ssl.create_default_context()]
    try:
        import certifi  # type: ignore
        contexts.append(ssl.create_default_context(cafile=certifi.where()))
    except ImportError:
        pass
    last = None
    for ctx in contexts:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "lyricvid"})
            with urllib.request.urlopen(req, context=ctx, timeout=60) as r, open(dest, "wb") as fh:
                shutil.copyfileobj(r, fh)
            return
        except (ssl.SSLError, urllib.error.URLError) as e:
            last = e
    raise LyricVidError(f"Couldn't download {url}: {last}")


def download_model(model_id: str, log=print) -> Path:
    """Download one catalog model into the models folder (Whisper checks the file's SHA-256)."""
    use_local_models()
    if model_id in WHISPER_MODELS:
        found = find_whisper_model(model_id)
        if found:
            log(f"  {model_id} is already on this PC: {found}")
            return found
        import whisper  # type: ignore
        target = MODELS_DIR / "whisper"
        log(f"  downloading Whisper {model_id} from {whisper._MODELS[model_id]}")
        return Path(whisper._download(whisper._MODELS[model_id], str(target), in_memory=False))
    if model_id == "demucs":
        from demucs.pretrained import get_model  # type: ignore
        repo = demucs_hf_repo()
        log("  downloading demucs htdemucs from " + (f"https://huggingface.co/{repo}" if repo else demucs_source()[0]))
        get_model("htdemucs")
        return demucs_local() or MODELS_DIR
    if model_id == "vad":
        # Same files torch.hub would fetch, put where torch.hub looks, so stable-ts finds them offline.
        import tempfile
        import zipfile
        target = torch_home() / "hub" / "snakers4_silero-vad_master"
        if (target / "hubconf.py").is_file():
            log(f"  Silero VAD is already on this PC: {target}")
            return target
        log(f"  downloading Silero VAD from {VAD_ZIP}")
        with tempfile.TemporaryDirectory() as tmp:
            z = Path(tmp) / "silero-vad.zip"
            fetch(VAD_ZIP, z)
            with zipfile.ZipFile(z) as zf:
                zf.extractall(tmp)
            top = next(d for d in Path(tmp).iterdir() if d.is_dir() and (d / "hubconf.py").is_file())
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.rmtree(target, ignore_errors=True)
            shutil.move(str(top), str(target))
        return target
    raise LyricVidError(f"Unknown model '{model_id}'. Run  python lyricvid.py models  to see the list.")


def load_whisper(name: str, log=print):
    """Load a Whisper model from this PC, downloading it into the models folder only the first time."""
    import stable_whisper  # type: ignore
    found = find_whisper_model(name)
    if found:
        log(f"  using the Whisper model in {found}")
        if Path(name).suffix == ".pt":
            return stable_whisper.load_model(str(found))
        return stable_whisper.load_model(name, download_root=str(found.parent))
    if Path(name).suffix == ".pt":
        raise LyricVidError(f"No Whisper model file at {name}")
    target = MODELS_DIR / "whisper"
    log(f"  downloading the '{name}' Whisper model once, into {target} (it stays there for next time)")
    return stable_whisper.load_model(name, download_root=str(target))


def find_vocals(folder: Path) -> Optional[Path]:
    """A vocals-only file in the project folder (vocals.wav, Vocals Stem.mp3...), if there is one."""
    for f in sorted(Path(folder).iterdir()):
        if f.is_file() and "vocal" in f.stem.lower() and f.suffix.lower() in (".wav", ".mp3", ".flac", ".m4a", ".ogg"):
            return f
    return None


def whisper_align(user: List[Line], audio: Path, words_only: bool = False, log=print,
                  model_name: str = "base", vad: bool = False, denoiser: Optional[str] = None) -> bool:
    """Optional: forced alignment with stable-ts (pip install stable-ts). Gives line AND word times.
    words_only=True keeps the existing line start times and only fills in per-word times.

    Tuning: a bigger model_name ('small', 'medium', 'large-v3') places words better but is slower and
    downloads more the first time. Aligning against a vocals-only file (a stem) helps the most with
    music; denoiser='demucs' separates the vocals itself (pip install demucs). vad=True uses Silero
    voice detection to keep words out of silences (downloads a small model on first use)."""
    import importlib.util
    if importlib.util.find_spec("stable_whisper") is None:
        return False
    extra = ", ".join(x for x in (f"model {model_name}", "voice detection" if vad else "",
                                  f"{denoiser} vocal separation" if denoiser else "") if x)
    log(f"  aligning {Path(audio).name} with Whisper (stable-ts; {extra})... this can take a few minutes")
    use_local_models()
    ffmpeg_on_path()
    model = load_whisper(model_name, log)
    lyric_lines = [l for l in user if l.text]
    text = "\n".join(l.text for l in lyric_lines)
    kw = {"vad": True} if vad else {}
    if denoiser:
        kw["denoiser"] = denoiser
    result = model.align(str(audio), text, language="en", original_split=True, **kw)
    words = [w for w in result.all_words()]
    wi = 0
    for l in lyric_lines:
        mine = l.text.split()
        got = words[wi:wi + len(mine)]
        if got:
            if not words_only:
                l.t = float(got[0].start)
            l.words = [(float(w.start), mine[k]) for k, w in enumerate(got)]
            if len(got) < len(mine):      # ran out of aligned words: glue the rest onto the last one
                t_last, w_last = l.words[-1]
                l.words[-1] = (t_last, " ".join([w_last] + mine[len(got):]))
        wi += len(mine)
    tidy_word_times(user)
    return True


def tidy_word_times(lines: List[Line]) -> int:
    """Make Whisper's word times agree with the line times. Returns how many lines changed.

    - Word times that can't be right are dropped, so the line falls back to estimated ones:
      words out of order, half or more of them on the same instant, or a second word that
      starts after the next line does (Whisper lost its place, as in long "la la" runs).
    - A line that appears only after two or more of its words were sung starts earlier. Whisper's
      first word often reaches back into the silence before it, so the line starts a little
      before the second word instead of at the first."""
    changed = 0
    prev_t = None
    for i, l in enumerate(lines):
        if l.t is None:
            continue
        if l.words and l.text:
            ts = [t for t, _ in l.words]
            nxt = next((m.t for m in lines[i + 1:] if m.t is not None), None)
            check = ts[1] if len(ts) > 1 else ts[0]
            if (ts != sorted(ts) or (len(ts) > 1 and len(set(ts)) <= len(ts) / 2)
                    or (nxt is not None and check >= nxt)):
                l.words = None
                changed += 1
            elif len(ts) > 1 and ts[1] < l.t - 0.3:
                new_t = max(ts[0], ts[1] - 0.4)
                if prev_t is not None:
                    new_t = max(new_t, prev_t + 0.5)
                if new_t < l.t:
                    l.t = round(new_t, 2)
                    changed += 1
        prev_t = l.t
    return changed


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


_TOOLS: dict = {}


def find_tool(name: str) -> Optional[str]:
    """Full path of ffmpeg or ffprobe. Looks on the PATH, then (Windows) on the PATH saved in the
    registry, because a program started before ffmpeg was installed (Resolve, say) still has the old
    PATH, then in winget's folders, and for ffmpeg last in imageio-ffmpeg's bundled copy."""
    if name in _TOOLS:
        return _TOOLS[name]
    found = shutil.which(name)
    if not found and os.name == "nt":
        dirs = []
        try:
            import winreg
            for hive, key in ((winreg.HKEY_CURRENT_USER, "Environment"),
                              (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment")):
                try:
                    with winreg.OpenKey(hive, key) as k:
                        dirs += os.path.expandvars(winreg.QueryValueEx(k, "Path")[0]).split(";")
                except OSError:
                    pass
        except ImportError:
            pass
        local = os.environ.get("LOCALAPPDATA", "")
        dirs.append(os.path.join(local, "Microsoft", "WinGet", "Links"))
        dirs += [str(x.parent) for x in Path(local, "Microsoft", "WinGet", "Packages").glob(f"*FFmpeg*/*/bin/{name}.exe")]
        found = next((os.path.join(d, name + ".exe") for d in dirs
                      if d and os.path.isfile(os.path.join(d, name + ".exe"))), None)
    if not found and name == "ffmpeg":
        try:
            import imageio_ffmpeg  # type: ignore
            found = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            pass
    _TOOLS[name] = found
    return found


def ffmpeg_exe() -> str:
    exe = find_tool("ffmpeg")
    if not exe:
        raise LyricVidError("ffmpeg not found. Install it (winget install ffmpeg, or https://ffmpeg.org/).")
    return exe


def ffmpeg_on_path() -> None:
    """Whisper (stable-ts) runs plain 'ffmpeg': put the one find_tool found on this process's PATH."""
    exe = find_tool("ffmpeg")
    if exe and not shutil.which("ffmpeg") and os.path.basename(exe).lower() == "ffmpeg.exe":
        os.environ["PATH"] = os.path.dirname(exe) + os.pathsep + os.environ.get("PATH", "")


def to_wav(src: Path, dst: Path) -> None:
    subprocess.run([ffmpeg_exe(), "-y", "-loglevel", "error", "-i", str(src),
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


def estimate_words(text: str, start: float, end: float) -> List[Tuple[float, str]]:
    """Guess word start times inside a line, weighted by word length."""
    ws = text.split()
    if not ws:
        return []
    span = max(0.3, min(end - start, 0.55 * len(ws) + 0.03 * len(text)) * 0.9)
    weights = [len(w) + 2 for w in ws]
    tot, acc, out = float(sum(weights)), 0.0, []
    for w, k in zip(ws, weights):
        out.append((round(start + span * acc / tot, 3), w))
        acc += k
    return out


def timed_lines(song: Song, s: dict) -> List[dict]:
    """Every visible lyric as a dict: start, end, text, section (carried forward), words, next."""
    lines = sorted([l for l in song.lines if l.t is not None], key=lambda l: l.t)
    out, section = [], None
    for i, l in enumerate(lines):
        if l.section:
            section = l.section
        if not l.text:
            continue
        nxt = lines[i + 1].t if i + 1 < len(lines) else (song.duration or l.t + s["max_line_seconds"])
        end = min(nxt, l.t + s["max_line_seconds"])
        if song.duration:
            end = min(end, song.duration)
        if end - l.t < s["min_line_seconds"]:
            end = l.t + s["min_line_seconds"]
        words = l.words if l.words else estimate_words(l.text, l.t, end)
        out.append({"start": l.t, "end": end, "text": l.text, "section": section,
                    "words": words, "words_estimated": not l.words, "gap_after": nxt - end})
    for i, d in enumerate(out):
        d["next"] = out[i + 1]["text"] if i + 1 < len(out) else None
        d["next_gap"] = (out[i + 1]["start"] - d["end"]) if i + 1 < len(out) else None
    return out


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


PEAKS_PER_SECOND = 100


def waveform_peaks(path: Path) -> Optional[str]:
    """Loudness peaks of an audio file, PEAKS_PER_SECOND per second, as base64 bytes (0-255), for the
    waveform in sync.html (a page opened from disk can't read the audio file itself). None without
    ffmpeg or numpy."""
    try:
        import base64
        import numpy as np
        raw = subprocess.run([ffmpeg_exe(), "-v", "error", "-i", str(path), "-ac", "1", "-ar", "8000", "-f", "s16le", "-"],
                             capture_output=True, check=True).stdout
    except (ImportError, OSError, subprocess.CalledProcessError, LyricVidError):
        return None
    x = np.abs(np.frombuffer(raw, dtype=np.int16).astype(np.float32))
    hop = 8000 // PEAKS_PER_SECOND
    x = x[:len(x) // hop * hop].reshape(-1, hop).max(axis=1)
    top = np.percentile(x, 99.5) or 1.0
    return base64.b64encode((np.sqrt(np.clip(x / top, 0, 1)) * 255).astype(np.uint8).tobytes()).decode("ascii")


def write_sync_page(song: Song, audio: Path, folder: Path, fps="30") -> None:
    folder, audio = Path(folder), Path(audio)
    tpl = (HERE / "sync_template.html").read_text(encoding="utf-8")
    vocals = find_vocals(folder)
    data = {"title": song.title, "artist": song.artist, "audio": audio.name, "fps": str(fps),
            "peaks": {"rate": PEAKS_PER_SECOND, "song": waveform_peaks(audio),
                      "vocals": waveform_peaks(vocals) if vocals else None,
                      "vocals_name": vocals.name if vocals else None},
            "lines": [{"text": l.text, "t": l.t, "section": l.section, "words": l.words} for l in song.lines]}
    blob = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    (folder / "sync.html").write_text(tpl.replace("__DATA__", blob), encoding="utf-8")


# --------------------------------------------------------------------------- project

def slugify(s: str) -> str:
    s = re.sub(r"[^\w\s-]", "", s, flags=re.U).strip().lower()
    return re.sub(r"[\s_-]+", "-", s)[:60] or "song"


class LyricVidError(Exception):
    pass


# --------------------------------------------------------------------------- beats

def read_mono(path: Path, rate: int = 22050):
    import numpy as np
    with wave.open(str(path), "rb") as w:
        sr, ch, n = w.getframerate(), w.getnchannels(), w.getnframes()
        data = np.frombuffer(w.readframes(n), dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        data = data.reshape(-1, ch).mean(axis=1)
    step = max(1, int(round(sr / rate)))
    return data[::step], sr / step


def detect_beats(audio: Path) -> dict:
    """Tempo + beat times with numpy only (spectral-flux onsets, autocorrelation tempo,
    dynamic-programming beat tracker). Returns {tempo, beats, bars}."""
    import numpy as np
    y, sr = read_mono(audio)
    n_fft, hop = 2048, 512
    if len(y) < n_fft * 4:
        return {"tempo": 0, "beats": [], "bars": []}
    frames = 1 + (len(y) - n_fft) // hop
    idx = np.arange(n_fft)[None, :] + hop * np.arange(frames)[:, None]
    spec = np.abs(np.fft.rfft(y[idx] * np.hanning(n_fft), axis=1))
    logspec = np.log1p(100 * spec)
    diff = np.maximum(0, np.diff(logspec, axis=0))
    low_bins = max(2, int(200 * n_fft / sr))           # kick / bass region weighs extra:
    bands = [diff[:, :low_bins].sum(axis=1), diff.sum(axis=1)]   # hi-hats alone shouldn't lead

    def clean(x):
        x = np.concatenate([[0], x])
        x = x - np.convolve(x, np.ones(16) / 16, mode="same")       # remove slow trend
        x = np.maximum(x, 0)
        return x / (x.std() + 1e-9)
    onset = clean(bands[0]) + 0.5 * clean(bands[1])
    fps = sr / hop
    t_off = (n_fft / 2) / sr                           # frame index -> time of the window centre

    # tempo: autocorrelation weighted towards ~120 bpm
    ac = np.correlate(onset, onset, mode="full")[len(onset) - 1:]
    lags = np.arange(len(ac))
    bpm = 60 * fps / np.maximum(lags, 1)
    ok = (bpm >= 60) & (bpm <= 200)
    weight = np.exp(-0.5 * (np.log2(np.maximum(bpm, 1) / 120) / 0.9) ** 2)
    score = np.where(ok, ac * weight, 0)
    period = int(lags[np.argmax(score)])
    tempo = 60 * fps / period

    # dynamic programming beat tracker (Ellis 2007)
    n = len(onset)
    cum, back = onset.copy(), -np.ones(n, dtype=int)
    lo, hi = int(round(period / 2)), int(round(period * 2))
    offsets = np.arange(-hi, -lo + 1)
    penalty = -100 * (np.log(-offsets / period)) ** 2
    for t in range(hi, n):
        prev = cum[t + offsets] + penalty
        k = int(np.argmax(prev))
        cum[t] = onset[t] + prev[k]
        back[t] = t + offsets[k]
    t = int(np.argmax(cum[-period:])) + n - period
    beats = []
    while t >= 0:
        beats.append(t)
        t = back[t]
    beats = np.array(beats[::-1]) / fps + t_off

    # bars: pick the phase (0-3) whose beats carry the most onset energy
    strength = [onset[((beats[p::4] - t_off) * fps).astype(int)].mean() if len(beats[p::4]) else 0
                for p in range(4)]
    phase = int(np.argmax(strength))
    return {"tempo": round(float(tempo), 2), "beats": [round(float(b), 3) for b in beats],
            "bars": [round(float(b), 3) for b in beats[phase::4]]}


def ensure_beats(folder: Path, log=print) -> dict:
    path = Path(folder) / "beats.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    try:
        b = detect_beats(Path(folder) / "song.wav")
    except ImportError:
        log("  beat detection needs numpy (pip install numpy) - skipped")
        return {"tempo": 0, "beats": [], "bars": []}
    path.write_text(json.dumps(b), encoding="utf-8")
    log(f"  beats: ~{b['tempo']:.0f} BPM, {len(b['beats'])} beats, {len(b['bars'])} bars")
    return b


# --------------------------------------------------------------------------- album art / background

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"}


_FILTERS: Optional[str] = None


def has_filter(name: str) -> bool:
    """Old ffmpeg builds miss filters (zoompan, eq). Check before using them."""
    global _FILTERS
    if _FILTERS is None:
        try:
            _FILTERS = subprocess.run([ffmpeg_exe(), "-hide_banner", "-filters"], capture_output=True,
                                      text=True).stdout
        except Exception:
            _FILTERS = ""
    return f" {name} " in _FILTERS


def ffmpeg(*args) -> None:
    subprocess.run([ffmpeg_exe(), "-y", "-loglevel", "error", *map(str, args)], check=True)


def fetch_cover(info: dict, folder: Path, log=print) -> Optional[Path]:
    """Save the track's artwork (YouTube Music thumbnail) as cover.jpg."""
    thumbs = sorted(info.get("thumbnails") or [], key=lambda t: (t.get("width") or 0) * (t.get("height") or 0))
    url = (thumbs[-1].get("url") if thumbs else None) or info.get("thumbnail")
    if not url:
        return None
    raw = folder / "_cover_download"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "lyricvid/0.1"})
        with urllib.request.urlopen(req, timeout=20) as r:
            raw.write_bytes(r.read())
        cover = folder / "cover.jpg"
        ffmpeg("-i", raw, "-frames:v", "1", "-q:v", "2", cover)
        log("  saved album art -> cover.jpg")
        return cover
    except Exception as e:
        log(f"  could not get album art: {e}")
        return None
    finally:
        raw.unlink(missing_ok=True)


def render_background(folder: Path, s: dict, duration: float, log=print) -> Optional[Path]:
    """background.mp4: the cover, blurred and darkened to fill the frame, with the sharp cover
    on top (settings 'cover_card': true). A video, not a still, so it can be any length in Resolve."""
    folder = Path(folder)
    cover = next((folder / n for n in ("cover.jpg", "cover.png") if (folder / n).exists()), None)
    if not cover:
        return None
    w, h, fps = int(s["width"]), int(s["height"]), s["fps"]
    out = folder / "background.mp4"
    bg = (f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},"
          f"boxblur=luma_radius={max(4, min(w, h) // 20)}:luma_power=3:chroma_radius={max(2, min(w, h) // 60)},"
          f"colorchannelmixer=rr=0.8:gg=0.8:bb=0.8")
    if s.get("cover_card", True):
        card = int(min(w, h) * 0.42)
        y = int(h * 0.12) if h > w else int((h - card) / 2 - h * 0.08)
        graph = (f"[0:v]{bg}[bg];[0:v]scale={card}:{card}:force_original_aspect_ratio=increase,"
                 f"crop={card}:{card}[c];[bg][c]overlay=(W-w)/2:{y},format=yuv420p")
    else:
        graph = f"[0:v]{bg},format=yuv420p"
    log("  rendering background.mp4 from the album art...")
    ffmpeg("-loop", "1", "-i", cover, "-filter_complex", graph, "-t", f"{duration:.3f}", "-r", fps,
           "-c:v", "libx264", "-preset", "veryfast", "-tune", "stillimage", "-crf", "20", out)
    return out


# --------------------------------------------------------------------------- media auto-placement

def media_files(folder: Path) -> List[Path]:
    d = Path(folder) / "media"
    return sorted([f for f in d.iterdir() if f.is_file() and f.suffix.lower() in IMAGE_EXT | VIDEO_EXT],
                  key=lambda f: f.name.lower()) if d.exists() else []


def media_cut_points(song: Song, beats: dict, every: int, mode: str) -> List[float]:
    """Cut times for media: every N beats, at every section, or every 4 s as a fallback."""
    end = song.duration
    if mode == "sections":
        cuts = [0.0] + [t for t, _ in section_markers(song) if t > 0.5]
    elif beats.get("beats") and every > 0:
        grid = beats["bars"] if every % 4 == 0 and beats.get("bars") else beats["beats"]
        step = every // 4 if grid is beats.get("bars") else every
        cuts = [0.0] + [t for t in grid[::max(step, 1)] if t > 0.5]
    else:
        cuts = [i * 4.0 for i in range(int(end // 4) + 1)]
    cuts = sorted(set(round(c, 3) for c in cuts if c < end - 0.5))
    return cuts + [end]


def video_duration(path: Path) -> float:
    try:
        probe = find_tool("ffprobe")
        if probe:
            r = subprocess.run([probe, "-v", "error", "-show_entries", "format=duration", "-of",
                                "default=nk=1:nw=1", str(path)], capture_output=True, text=True, check=True)
            return float(r.stdout.strip())
        # no ffprobe (e.g. only imageio-ffmpeg's ffmpeg): read "Duration: 00:01:02.50" from ffmpeg -i
        r = subprocess.run([ffmpeg_exe(), "-hide_banner", "-i", str(path)], capture_output=True, text=True)
        h, m, sec = re.search(r"Duration: (\d+):(\d+):([\d.]+)", r.stderr).groups()
        return int(h) * 3600 + int(m) * 60 + float(sec)
    except Exception:
        return 0.0


def render_still(src: Path, dst: Path, seconds: float, s: dict, kenburns: bool, variant: int) -> None:
    """Turn a picture into a clip of exactly `seconds`, filling the frame, with a slow zoom or pan."""
    clk = Clock(s["fps"])
    w, h, fps = int(s["width"]), int(s["height"]), clk.num / clk.den
    frames = max(1, int(round(seconds * fps)))
    enc = ["-frames:v", frames, "-r", f"{fps:.6f}", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
           "-pix_fmt", "yuv420p"]
    if kenburns and has_filter("zoompan"):
        fill = f"scale={w * 2}:{h * 2}:force_original_aspect_ratio=increase,crop={w * 2}:{h * 2}"
        z = 0.12 / frames     # zoom 1.0 -> 1.12 over the clip
        moves = [(f"1+{z}*on", "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"),
                 (f"1.12-{z}*on", "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"),
                 ("1.12", f"(iw-iw/zoom)*on/{frames}", "ih/2-(ih/zoom/2)"),
                 ("1.12", "iw/2-(iw/zoom/2)", f"(ih-ih/zoom)*(1-on/{frames})")]
        zz, xx, yy = moves[variant % len(moves)]
        ffmpeg("-i", src, "-vf", f"{fill},zoompan=z='{zz}':x='{xx}':y='{yy}':d={frames}:s={w}x{h}:fps={fps:.6f}",
               *enc, dst)
        return
    if kenburns:          # pan across a slightly enlarged picture (no zoompan in this ffmpeg)
        bw, bh = (int(w * 1.15) // 2) * 2, (int(h * 1.15) // 2) * 2
        fill = f"scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh}"
        moves = [("(in_w-out_w)*n/{f}", "(in_h-out_h)/2"), ("(in_w-out_w)*(1-n/{f})", "(in_h-out_h)/2"),
                 ("(in_w-out_w)/2", "(in_h-out_h)*(1-n/{f})"), ("(in_w-out_w)/2", "(in_h-out_h)*n/{f}")]
        xx, yy = (m.format(f=frames) for m in moves[variant % len(moves)])
        vf = f"{fill},crop={w}:{h}:x='{xx}':y='{yy}'"
    else:
        vf = f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}"
    ffmpeg("-loop", "1", "-r", f"{fps:.6f}", "-i", src, "-vf", vf, *enc, dst)


def plan_media(folder: Path, every: int = 8, mode: str = "beats", kenburns: bool = True,
               shuffle: bool = False, log=print) -> List[dict]:
    """Lay the files in media/ end to end over the song, cutting on the beat grid (or sections).
    Pictures are rendered to clips (with a Ken Burns move) in media/_render/.
    Writes media_plan.json: [{file, start, end, in}] in seconds. Videos start at their beginning."""
    folder = Path(folder)
    song, s, _ = load_project(folder)
    files = media_files(folder)
    if not files:
        raise LyricVidError(f"No pictures or videos in {folder / 'media'}")
    if shuffle:
        random.Random(len(files)).shuffle(files)
    beats = ensure_beats(folder, log) if mode == "beats" else {}
    cuts = media_cut_points(song, beats, every, mode)
    rdir = folder / "media" / "_render"
    rdir.mkdir(exist_ok=True)
    plan = []
    for i, (a, b) in enumerate(zip(cuts, cuts[1:])):
        src = files[i % len(files)]
        dur = b - a
        if src.suffix.lower() in IMAGE_EXT:
            dst = rdir / f"{i:03d}_{src.stem}_{int(dur * 1000)}{'_kb' if kenburns else ''}.mp4"
            if not dst.exists():
                log(f"  rendering {src.name} ({dur:.1f}s){' with zoom' if kenburns else ''}...")
                render_still(src, dst, dur, s, kenburns, i)
            plan.append({"file": str(dst), "start": a, "end": b, "in": 0.0, "source": src.name})
        else:
            length = video_duration(src) or dur
            plan.append({"file": str(src), "start": a, "end": a + min(dur, length), "in": 0.0, "source": src.name})
    (folder / "media_plan.json").write_text(json.dumps(plan, indent=1), encoding="utf-8")
    log(f"  planned {len(plan)} media clips from {len(files)} files")
    return plan


def update_settings(folder: Path, changes: dict) -> dict:
    path = Path(folder) / "project.json"
    proj = json.loads(path.read_text(encoding="utf-8"))
    proj.setdefault("settings", {}).update(changes)
    path.write_text(json.dumps(proj, indent=2, ensure_ascii=False), encoding="utf-8")
    return {**DEFAULT_SETTINGS, **proj["settings"]}


def add_history(folder: Path, what: str, **extra) -> None:
    """Note in project.json what was just done to the project (newest last, 20 kept).
    The Resolve panel shows these when it opens, so you can see where you left off."""
    path = Path(folder) / "project.json"
    try:
        proj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    hist = proj.setdefault("history", [])
    hist.append({"time": time.strftime("%Y-%m-%d %H:%M"), "what": what, **extra})
    del hist[:-20]
    path.write_text(json.dumps(proj, indent=2, ensure_ascii=False), encoding="utf-8")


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
    folder = Path(folder)            # the Resolve panel passes plain strings
    song, s, audio = load_project(folder)
    base = slugify(f"{song.artist} {song.title}")
    write_fcpxml(song, s, audio, folder / f"{base}.fcpxml")
    write_srt(song, s, folder / f"{base}.srt")
    write_sync_page(song, audio, folder, s.get("fps", "30"))
    log(f"  wrote {base}.fcpxml, {base}.srt, sync.html  ({len(timed_events(song, s))} lyric clips)")


def create_project(url: str, lyrics_text: str, out_root, audio_file=None, title=None, artist=None,
                   timing: str = "auto", settings: Optional[dict] = None, log=print,
                   cover_file=None) -> Path:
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
            done = whisper_align(lines, audio, log=log)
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
    if cover_file:
        ffmpeg("-i", cover_file, "-frames:v", "1", "-q:v", "2", folder / "cover.jpg")
    elif info:
        fetch_cover(info, folder, log)
    ensure_beats(folder, log)
    export_all(folder, log)
    add_history(folder, f"Created the project: {sum(1 for l in lines if l.text)} lyric lines, timing from {source}")
    return folder


def cmd_new(args) -> None:
    settings = {"fps": args.fps, "font": args.font, "font_size": args.font_size,
                "media_layers": args.media_layers}
    if args.vertical:
        args.res = "1080x1920"
        settings["vertical"] = True
    if args.res:
        w, h = args.res.lower().split("x")
        settings.update({"width": int(w), "height": int(h)})
    folder = create_project(args.url, Path(args.lyrics).read_text(encoding="utf-8-sig"), args.out,
                            audio_file=args.audio, title=args.title, artist=args.artist,
                            timing=args.timing, settings=settings, cover_file=args.cover)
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
    add_history(folder, f"Rebuilt the files from {'the saved ' + Path(args.lrc).name if args.lrc else 'lyrics.lrc'}")


def cmd_beats(args) -> None:
    f = Path(args.project) / "beats.json"
    if args.force:
        f.unlink(missing_ok=True)
    b = ensure_beats(Path(args.project))
    add_history(args.project, f"Detected beats: {round(b.get('tempo') or 0)} BPM, {len(b.get('bars') or [])} bars")


def cmd_background(args) -> None:
    folder = Path(args.project)
    if args.cover:
        ffmpeg("-i", args.cover, "-frames:v", "1", "-q:v", "2", folder / "cover.jpg")
    song, s, _ = load_project(folder)
    if args.no_card:
        s = update_settings(folder, {"cover_card": False})
    out = render_background(folder, s, song.duration)
    if out:
        add_history(folder, "Rendered background.mp4")
    print(f"  wrote {out}" if out else "  no cover.jpg in the project - pass --cover <image>")


def cmd_media(args) -> None:
    plan = plan_media(Path(args.project), every=args.every, mode=args.mode,
                      kenburns=not args.no_zoom, shuffle=args.shuffle)
    add_history(args.project, f"Planned {len(plan or [])} media clips (every {args.every} beats, {args.mode})")


def cmd_models(args) -> None:
    for model_id in args.get or []:
        path = download_model(model_id)
        print(f"  {model_id} ready: {path}")
    print(f"Models folder: {MODELS_DIR}\n")
    for r in model_catalog():
        state = f"on this PC: {r['path']}" if r["path"] else "not downloaded"
        print(f"{r['id']:15s} {r['kind']:16s} ~{r['mb'] or '?':>5} MB  {state}\n"
              f"{'':15s} {r['use']}\n{'':15s} source: {r['source']}\n{'':15s} {r['license']}, {r['project']}\n")


def cmd_words(args) -> None:
    folder = Path(args.project)
    song, s, audio = load_project(folder)
    source = Path(args.vocals) if args.vocals else (None if args.no_vocals else find_vocals(folder))
    if source:
        print(f"  using the vocals in {source.name} (use --no-vocals to align against the full song)")
    total = sum(1 for l in song.lines if l.text)
    before = sum(1 for l in song.lines if l.text and l.words)
    if not whisper_align(song.lines, source or audio, words_only=True, model_name=args.model,
                         vad=args.vad, denoiser="demucs" if args.demucs else None):
        raise LyricVidError("Word timing needs stable-ts:  pip install stable-ts")
    timed = sum(1 for l in song.lines if l.text and l.words)
    how = ", ".join(x for x in (f"model {args.model}", f"vocals from {source.name}" if source else "",
                                 "voice detection" if args.vad else "", "demucs" if args.demucs else "") if x)
    if before and timed < before // 2:
        # a run that lost its way (voice detection on a full song hears the music as silence) shouldn't
        # throw away word times that were there
        add_history(folder, f"Whisper run kept out: it timed only {timed} of {total} lines ({how}); "
                            f"the {before} timed lines from before were kept")
        raise LyricVidError(f"Whisper only found word times for {timed} of {total} lines (there were {before}), "
                            "so lyrics.lrc was left as it was. Voice detection often fails on a full song: try "
                            "without it, or with a vocals stem or Separate vocals.")
    (folder / "lyrics.lrc").write_text(to_lrc(song), encoding="utf-8")
    export_all(folder)
    add_history(folder, f"Added Whisper word times to {timed} of {total} lines ({how})")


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
    n.add_argument("--vertical", action="store_true", help="9:16 for Shorts / Reels / TikTok (1080x1920)")
    n.add_argument("--cover", help="album art image to use instead of the YouTube thumbnail")
    n.set_defaults(func=cmd_new)

    bt = sub.add_parser("beats", help="detect tempo, beats and bars -> beats.json")
    bt.add_argument("project")
    bt.add_argument("--force", action="store_true", help="re-detect even if beats.json exists")
    bt.set_defaults(func=cmd_beats)

    bg = sub.add_parser("background", help="render background.mp4 (blurred album art)")
    bg.add_argument("project")
    bg.add_argument("--cover", help="use this image as the album art")
    bg.add_argument("--no-card", action="store_true", help="only the blurred art, no sharp cover on top")
    bg.set_defaults(func=cmd_background)

    md = sub.add_parser("media", help="lay out media/ pictures and clips over the song -> media_plan.json")
    md.add_argument("project")
    md.add_argument("--every", type=int, default=8, help="cut every N beats (default 8 = two bars)")
    md.add_argument("--mode", choices=["beats", "sections", "even"], default="beats")
    md.add_argument("--no-zoom", action="store_true", help="no Ken Burns zoom on pictures")
    md.add_argument("--shuffle", action="store_true")
    md.set_defaults(func=cmd_media)

    wd = sub.add_parser("words", help="add per-word timing for karaoke with Whisper (pip install stable-ts)")
    wd.add_argument("project")
    wd.add_argument("--model", default="base",
                    help="tiny, base (default), small, medium or large-v3 (bigger is more accurate but slower), "
                         "or the path of a Whisper .pt file")
    wd.add_argument("--vocals", help="align against this vocals-only file (a stem). A file with 'vocal' in its "
                                     "name in the project folder is used automatically")
    wd.add_argument("--no-vocals", action="store_true", help="ignore a vocals file in the project folder")
    wd.add_argument("--vad", action="store_true", help="Silero voice detection: keeps words out of silences")
    wd.add_argument("--demucs", action="store_true", help="separate the vocals first (pip install demucs)")
    wd.set_defaults(func=cmd_words)

    md = sub.add_parser("models", help="list the models word timing can use (and their sources), or download one")
    md.add_argument("--get", nargs="+", metavar="MODEL",
                    help="download these into the models folder now: a Whisper size, demucs, or vad")
    md.set_defaults(func=cmd_models)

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
