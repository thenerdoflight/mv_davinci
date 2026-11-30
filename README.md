# lyricvid — lyric video scaffolding for DaVinci Resolve

Give it a YouTube Music link and the lyrics. It builds a ready-to-edit Resolve timeline:

| Track | What's there |
|---|---|
| **Lyrics** (top) | One animated title per lyric line, timed to the song (karaoke word highlight optional) |
| **Next line** | The coming lyric, small and dimmed, under the current one (optional) |
| **Media 1, 2…** | Your pictures and clips from `media/`, cut on the beat, pictures with a slow zoom or pan |
| **Background** (V1) | The album art, blurred, with the sharp cover on top |
| **A1** | The song, with bar or beat markers on it, plus section markers (Verse, Chorus…) on the timeline |

The lyrics stay on top, so anything on the lower tracks sits underneath them.

## Setup (once per PC)

You need Python 3.9+ and [ffmpeg](https://ffmpeg.org/) on your PATH. A recent ffmpeg is best: older builds (before roughly 2015) have no `zoompan` filter, so pictures get a slow pan instead of a zoom.

```powershell
pip install -r requirements.txt
```

To use it inside Resolve as well, install the title styles and the LyricVid panel. Restart Resolve afterwards.

```powershell
python lyricvid_templates.py install
```

## Inside Resolve: the LyricVid panel

Open it from **Workspace → Scripts → LyricVid** (this works in the free version).

The box at the top, **Where you left off**, opens on the project behind the timeline you have open (or the last one you used). It shows the lyrics and timeline state and the last things done to the project, from the panel or the command line. It also tells you when `lyrics.lrc` changed after the lyrics were last placed, so you know to re-time.

Resolve runs the panel in its own Python, which may not have yt-dlp, stable-ts or demucs. When it doesn't, the panel does those jobs (New song, Whisper, model downloads) with a Python on your PATH that does, in a separate window, so Resolve stays usable. When that window says Done, click **Refresh**.

Hover over any control to see what it does. **Re-time lyrics** turns orange when `lyrics.lrc` is newer than the lyrics on the timeline.

1. **Song**
   - **New song…** opens a small window: paste the YouTube Music link and the lyrics, then click **Download & time lyrics**. Or click **Browse…** to open a project folder you already made.
   - **Fix timing by ear** opens `sync.html`, a timeline that works like Resolve's (see [Fix the timing](#fix-the-timing)). <kbd>Ctrl</kbd>+<kbd>S</kbd> there saves straight into `lyrics.lrc`; then click **Refresh** and **Re-time lyrics**. If your browser downloaded the file instead, use **Load saved timing…** and pick it. The old timing is kept as `lyrics.lrc.bak`.
2. **Look**
   - **Main style:** pick an installed style and click **Add to pool**. If Resolve won't let a script do that, drag the style from **Effects → Titles → LyricVid** onto any timeline once and delete it from the timeline again. It stays in the Media Pool. Then click **Refresh**. Any Fusion title in the Media Pool works, including a Text+ you styled yourself.
   - **Section styles:** give parts of the song their own style. **Song sections** lists the song's sections. Pick one in **Style a section**, pick a style, and click **Set**. You can also type the list, for example `Chorus=LyricVid Big Center; Bridge=LyricVid Spin In`. A name covers every section that starts with it, so `Verse` covers *Verse 1* and *Verse 2*. The most specific name wins, so `Chorus 3=…` overrides `Chorus=…` for the last chorus.
   - **Show next line**, **UPPERCASE**, **Wrap after N characters**, and **Vertical 9:16** (1080×1920 for Shorts, Reels and TikTok, with the lyrics raised above the app buttons).
3. **Music & media**
   - **Beat markers:** bars, every beat, or none.
   - **Album art background.**
   - **Auto-place media/ folder:** cut every N beats (8 = two bars), or at each section, or evenly. Optionally zoom/pan pictures and shuffle.
4. **Build**
   - **Build new timeline** does everything above in one go.
   - **Re-time lyrics** replaces only the *Lyrics* and *Next line* clips. Use it after fixing the timing; nothing else moves.
   - **Redo media**, **Redo background** and **Redo beat markers** each redo one part on the open timeline. Media you added by hand from outside the project's `media/` folder is never removed.

The panel saves these choices in the project folder, so they come back next time.

## Karaoke (word-by-word highlight)

Choose **LyricVid Karaoke** as the style, or only for some sections (`Chorus=LyricVid Karaoke`). Each line shows dimmed, and the highlight fills in word by word.

The panel takes word times from `lyrics.lrc`. Lines without word times get estimated ones. For exact word timing:

- in the panel, click **Run Whisper (stable-ts)**. It runs in its own window for a few minutes while Resolve stays usable. Leave **Run as administrator** ticked if stable-ts is installed for all users; Windows then asks for permission. When that window says Done, click **Refresh**, then **Re-time lyrics**.
- or install Whisper alignment and run the `words` command:

```powershell
pip install stable-ts
```
```powershell
python lyricvid.py words "projects/<artist-song>"
```

  It also checks the word times against the line times. If two or more words of a line are sung before the line appears, the line moves earlier. If Whisper lost its place (words out of order, or starting after the next line), that line's word times are dropped and estimated instead.
- **Tuning Whisper**, if words light up too early or too late:
  - **Vocals file…** (or `--vocals file.wav`): give it a vocals-only stem. This helps the most, because Whisper then hears no instruments. A file with "vocal" in its name in the project folder is used automatically.
  - **Whisper model** (or `--model`): `small` places words better than `base`; `medium` and `large-v3` are better still but much slower on a CPU, and download 1.5–3 GB once.
  - **Voice detection** (or `--vad`): keeps words out of silent stretches. It downloads a small model the first time.
  - `--demucs` separates the vocals itself when you have no stem (`pip install demucs` first).
  - **Models stay on your PC.** Each model downloads only once, into the `models/` folder next to `lyricvid.py`. After that, word timing runs offline. Whisper also uses models already in its usual cache (`~/.cache/whisper`).
    - **Models…** in the panel, or `python lyricvid.py models`, lists every model it can use: what each is for, its size, whether it's on this PC, and where it downloads from.
    - Download one ahead of time with **Download selected**, or `python lyricvid.py models --get small demucs vad`.
    - `--model path\to\file.pt` uses a Whisper model file you already have.

    | Model | Used for | Downloads from | License |
    |---|---|---|---|
    | Whisper `tiny` … `large-v3`, `.en`, `large-v3-turbo` | Word timing | `openaipublic.azureedge.net` (OpenAI; the file's SHA-256 is checked) | MIT, [openai/whisper](https://github.com/openai/whisper) |
    | demucs `htdemucs` | Separate vocals | Hugging Face [`adefossez/HTDemucs`](https://huggingface.co/adefossez/HTDemucs), or else `dl.fbaipublicfiles.com` | MIT, [facebookresearch/demucs](https://github.com/facebookresearch/demucs) |
    | Silero VAD | Voice detection | GitHub [`snakers4/silero-vad`](https://github.com/snakers4/silero-vad) (master branch) | MIT |

  - If a Whisper run times far fewer lines than `lyrics.lrc` already had, the file is left as it was. Voice detection on a full song can do this, because it takes the music for silence.
- or type word times by hand in `lyrics.lrc`, in this format: `[00:12.00]<00:12.00>Walking <00:12.45>down <00:12.80>the road`

## Animation styles (keyframe templates)

Watch and tweak every style in your browser. The page has a live editor, a sample-lyric box and a 9:16 switch:

```powershell
python lyricvid_templates.py preview
```

The styles are defined in [presets.json](presets.json). Each preset sets:

- **look:** font, style, size, position (`center`), colour, tracking, shadow, outline.
- **per_char keyframes:** `opacity`, `scale`, `rotation` and `offset`, as `[frame, value]` pairs. Every letter plays them, `stagger` frames after the letter before it. With 0, the whole line moves together.
- **out_frames:** how long the line takes to fade out at the end of its clip.
- **ease:** `smooth` (ease in/out) or `linear`.
- **type `karaoke`:** sets `dim_color`, `dim_alpha` and `highlight_color` instead of keyframes.

Example: letters fall in from above and overshoot a little:

```json
{
  "name": "Bounce",
  "stagger": 1,
  "per_char": {
    "opacity": [[0, 0], [4, 1]],
    "offset": { "from": [0, 0.05], "frames": 10 },
    "scale": [[0, 0.8], [8, 1.1], [12, 1]]
  }
}
```

After editing, run `python lyricvid_templates.py install` and restart Resolve.

The in-animation always plays at the start of a lyric clip and the fade-out at its end, however long the clip is. This works the same way as Resolve's built-in animated titles, with a Keyframe Stretcher.

## Make a project from the command line

1. Paste the lyrics into a text file, for example `lyrics.txt`. Put one lyric on each line. Blank lines and headers like `[Chorus]` become sections.
2. Run:

```powershell
python lyricvid.py new "https://music.youtube.com/watch?v=XXXXXXXX" lyrics.txt
```

Add `--vertical` for 9:16, or `--cover art.jpg` to use your own album art.

This creates `projects/<artist-song>/`, which contains:

- `song.wav`: the audio
- `lyrics.lrc`: the timing, optionally with word times. This is the file you edit.
- `sync.html`: a page for fixing the timing by ear
- `beats.json`: tempo, beats and bars, from built-in beat detection (needs numpy)
- `cover.jpg`: the album art from YouTube Music
- `<artist-song>.fcpxml` and `.srt`: for importing without the panel
- `media/`: put your pictures and clips here

More commands:

```text
python lyricvid.py build <folder>        regenerate files after editing lyrics.lrc (--lrc <file> from sync.html)
python lyricvid.py media <folder>        plan/render media/ (--every 8, --mode beats|sections|even, --no-zoom, --shuffle)
python lyricvid.py background <folder>   render background.mp4 (--cover <image>, --no-card)
python lyricvid.py beats <folder>        detect beats again (--force)
python lyricvid.py words <folder>        add Whisper word timing for karaoke
```

### Where the timing comes from

The tool uses the first of these that works:

1. Timestamps already in your lyrics file, if you pasted an `.lrc`.
2. Synced lyrics from [lrclib.net](https://lrclib.net). It's free and only receives the song title and artist. Your own wording is kept, and only the times are copied over.
3. Whisper alignment, if you installed `stable-ts`. It gives word times too.
4. Lines spread evenly over the song. This is only a rough start, so fix it with `sync.html`.

To force one of these, add `--timing lrclib|whisper|even`.

## Fix the timing

- **By ear:** open `sync.html` in a browser (the panel's **Fix timing by ear** does this). It works like Resolve's timeline:
  - **Timeline:** like Resolve's. It has a timecode ruler starting at 01:00:00:00, a Lyrics track and a Words track, and the song as an audio track (the vocals too, if the project has a vocals file). Sung words line up with the bumps in the vocals.
  - **Right-click** a word, a line or empty space for everything you can do there, with its shortcut. That includes snapping a word to the nearest vocal onset, spreading a line's words evenly, and clearing word times.
  - **Drag** a word to move its start, or its right edge to move the next word. Drag a line to move it with its words, or only its left edge to move just the line. Drag the ruler to scrub. Drags snap to the playhead, word starts and vocal onsets (<kbd>N</kbd> turns snapping off).
  - **Keys, as in Resolve:**
    - <kbd>Space</kbd> plays and pauses. <kbd>J</kbd>/<kbd>K</kbd>/<kbd>L</kbd> shuttle.
    - <kbd>←</kbd>/<kbd>→</kbd> step one frame (<kbd>Shift</kbd>: one second). <kbd>↑</kbd>/<kbd>↓</kbd> jump between lines.
    - <kbd>,</kbd>/<kbd>.</kbd> nudge the selection one frame (<kbd>Shift</kbd>: five frames). <kbd>Enter</kbd> starts it at the playhead.
    - <kbd>Ctrl</kbd>+<kbd>B</kbd> splits a word into parts. <kbd>Ctrl</kbd>+<kbd>Z</kbd> undoes and <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>Z</kbd> redoes.
    - <kbd>Z</kbd>/<kbd>Shift</kbd>+<kbd>Z</kbd> zoom to the line or to the whole song. <kbd>?</kbd> lists every shortcut.
  - **Stamping while it plays:** <kbd>M</kbd> marks the outlined line at the playhead. Its word times move along with it. <kbd>W</kbd> switches <kbd>M</kbd> to marking each word of the line as it's sung. Words you don't mark are spread evenly between the ones you do. <kbd>B</kbd> adds a break, where the lyrics leave the screen.
  - **Syllables:** select a word and press <kbd>Ctrl</kbd>+<kbd>B</kbd> to split it into parts that light up separately, for example `por|tion` when one part is held longer. With the playhead inside the word, the second part starts there. <kbd>Ctrl</kbd>+<kbd>J</kbd> joins the parts again. In `lyrics.lrc`, parts are written with no space between them: `<00:12.00>por<00:12.40>tion`.
  - **Saving:** <kbd>Ctrl</kbd>+<kbd>S</kbd>. In Edge or Chrome, pick the project's `lyrics.lrc` the first time. After that, Ctrl+S saves straight into it, and you then click **Refresh** and **Re-time lyrics** in the panel. Other browsers download `lyrics.lrc`; load it with **Load saved timing…** in the panel, or run:

```powershell
python lyricvid.py build "projects/<artist-song>" --lrc "$HOME\Downloads\lyrics.lrc"
```

  - Unsaved edits survive a reload: the page offers to restore them.

- **By hand:** edit the `[mm:ss.xx]` times in `lyrics.lrc`, then run `build`.

Then click **Re-time lyrics** in the panel. Your media and background stay as they are.

## Bring it into Resolve without the panel

This route gives plain, unanimated titles and none of the media or background features. Use the panel for those.

1. Go to **File → Import → Timeline…** (Ctrl+Shift+I) and pick the `.fcpxml`.
2. Accept the project settings it proposes (frame rate and resolution).
3. Style the lyric clips in the Inspector.
4. Drag pictures and videos onto the placeholder tracks.

## Options for `new`

```text
--fps 23.976|24|25|29.97|30|50|59.94|60   (default 30)
--res 1920x1080 | 3840x2160               or --vertical for 1080x1920
--font "Arial"  --font-size 80            (FCPXML route only; panel styles use presets.json)
--media-layers 2                          empty tracks under the lyrics
--audio song.mp3                          use a local file instead of downloading
--cover art.jpg                           album art to use instead of the YouTube thumbnail
--title / --artist                        override the detected names
```

Other defaults live in `project.json` → `settings`, such as the longest time a line stays on screen and `cover_card` (sharp cover on the background).

Only download music you have the rights to use.
