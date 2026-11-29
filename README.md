# lyricvid — lyric video scaffolding for DaVinci Resolve

Give it a YouTube Music link and the lyrics. It builds a ready-to-edit Resolve timeline:

| Track | What's there |
|---|---|
| **V4** (top) | One editable title per lyric line, timed to the song |
| **V3, V2** | Empty "MEDIA LAYER" placeholders: drop your pictures and videos here |
| **V1** | Empty, for a background |
| **A1** | The song, with markers at each section (Verse, Chorus, ...) |

The lyrics stay on top, so anything you add on V1 to V3 sits underneath them.

## Setup (once)

You need Python 3.9+ and [ffmpeg](https://ffmpeg.org/) on your PATH.

```powershell
pip install -r requirements.txt
```

To use it inside Resolve as well, install the animated title styles and the LyricVid panel. Restart Resolve afterwards.

```powershell
python lyricvid_templates.py install
```

## Inside Resolve: the LyricVid panel

Open it from **Workspace → Scripts → LyricVid** (this works in the free version).

1. **Song:** paste the YouTube Music link and the lyrics, then click **Download & time lyrics**. Or click **Browse…** to pick a project folder you already made.
2. **Look:** choose an installed style (Fade, Rise, Drop, Pop, Typewriter, Spin In, Big Center, Static) and click **Use**.
   - The panel tries to add the style to the Media Pool for you. If Resolve won't let it, drag the style from **Effects → Titles → LyricVid** into the Media Pool once, then click **Refresh**.
   - **Any** Fusion title in the Media Pool works, including a Text+ you styled yourself.
3. **Build:**
   - **Build new timeline** creates the tracks, the song, the section markers and one animated title per lyric.
   - **Update lyrics in current timeline** replaces only the clips on the *Lyrics* track. Use it after fixing the timing; your pictures and videos on the other tracks stay where they are.

Other options are UPPERCASE, wrapping long lines onto two lines, and the number of empty media tracks.

Each lyric is a separate clip. Its text, font, size, position, colour, shadow and per-letter stagger can be edited in the Inspector.

## Animation styles (keyframe templates)

The styles are defined in [presets.json](presets.json) and are meant to be edited. Each preset sets:

- **look:** font, style, size, position (`center`), colour, tracking, shadow, outline.
- **per_char keyframes:** `opacity`, `scale`, `rotation` and `offset`, as `[frame, value]` pairs. Every letter plays them, `stagger` frames after the letter before it. With 0, the whole line moves together.
- **out_frames:** how long the line takes to fade out at the end of its clip.
- **ease:** `smooth` (ease in/out) or `linear`.

Example: a style where letters fall in from above and overshoot a little:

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

Run `python lyricvid_templates.py install` again after editing, then restart Resolve.

The in-animation always plays at the start of a lyric clip and the fade-out at its end, however long the clip is. This works the same way as Resolve's built-in animated titles, with a Keyframe Stretcher.

## Make a project

1. Paste the lyrics into a text file, for example `lyrics.txt`. Put one lyric on each line. Blank lines and headers like `[Chorus]` become markers.
2. Run:

```powershell
python lyricvid.py new "https://music.youtube.com/watch?v=XXXXXXXX" lyrics.txt
```

This creates `projects/<artist-song>/`, which contains:

- `song.wav`: the audio
- `lyrics.lrc`: the timing. This is the file you edit.
- `sync.html`: a page for fixing the timing by ear
- `<artist-song>.fcpxml`: the timeline for Resolve
- `<artist-song>.srt`: the same lyrics as subtitles, if you'd rather work that way
- `media/`: a folder for your pictures and clips

### Where the timing comes from

The tool uses the first of these that works:

1. Timestamps already in your lyrics file, if you pasted an `.lrc`.
2. Synced lyrics from [lrclib.net](https://lrclib.net). It's free and only receives the song title and artist. Your own wording is kept, and only the times are copied over.
3. Whisper alignment, if you installed `stable-ts` (optional, slow).
4. Lines spread evenly over the song. This is only a rough start, so fix it with `sync.html`.

To force one of these, add `--timing lrclib|whisper|even`.

## Fix the timing (before you add media)

- **By ear:** open `sync.html` in a browser and play the song.
  - <kbd>Space</kbd> stamps the outlined line.
  - <kbd>B</kbd> adds a break, where the lyrics leave the screen.
  - <kbd>Backspace</kbd> undoes the last stamp.
  - Click any line to jump back to it.
  - When you're done, click **Save lyrics.lrc**, then run:

```powershell
python lyricvid.py build "projects/<artist-song>" --lrc "$HOME\Downloads\lyrics.lrc"
```

- **By hand:** edit the `[mm:ss.xx]` times in `lyrics.lrc`, then run:

```powershell
python lyricvid.py build "projects/<artist-song>"
```

## Bring it into Resolve without the panel

This route gives plain, unanimated titles. Use the panel above for the animated styles.

1. Go to **File → Import → Timeline…** (Ctrl+Shift+I) and pick the `.fcpxml`.
2. Accept the project settings it proposes (frame rate and resolution).
3. Select the lyric clips on V4 and style them in the Inspector (font, size, position, shadow). You can also right-click a title and convert it to Text+ / Fusion for animation.
4. Drag pictures and videos onto V2 and V3 over the placeholders. Use the section markers on A1 to snap cuts to the song.

> Re-importing creates a **new** timeline. Get the timing right first, then add your media.

## Options

```text
--fps 23.976|24|25|29.97|30|50|59.94|60   (default 30)
--res 1920x1080 | 3840x2160 | 1080x1920   (vertical for Shorts/Reels)
--font "Arial"  --font-size 80
--media-layers 2                          empty tracks under the lyrics
--audio song.mp3                          use a local file instead of downloading
--title / --artist                        override the detected names
```

Other defaults, such as the longest time a line stays on screen and the font colour, live in `project.json` → `settings`. Re-run `build` after you change them.

Only download music you have the rights to use.
