# RS Studio — Guitar Pro → Rocksmith 2014 CDLC Builder

> **Turn any Guitar Pro 7/8 file into a playable Rocksmith 2014 CDLC in minutes with no manual syncing**

---

## Features

**Auto-fetch everything**
Paste a YouTube URL and RS Studio downloads the audio, reads the video title to auto-correct song metadata, fetches album art from iTunes, and pulls synced lyrics from lrclib.net — all in one click.

**Guitar Pro conversion**
Reads `.gp` (Guitar Pro 7/8) files directly. Extracts tempo maps, time signatures, notes, chords, bends, slides, hammer-ons/pull-offs, palm mutes, harmonics, vibrato, tremolo, sections, and more. Exports full Rocksmith 2014 arrangement XML (Lead, Rhythm, and Bass).

**PDF tab import**
No Guitar Pro file? Click **📄 Import PDF Tab** and hand RS Studio 1-3 Ultimate Guitar print-to-PDF tabs (bass/lead/rhythm) for a song — it reads the notes, rhythm, tempo, tuning, sections, and lyrics straight off the PDF and builds a `.gp5` file for you automatically, no lyrics file or extra prompts needed. If the PDF has a lyric line, RS Studio uses the timed `.lrc` pdf2gp builds from it directly (Auto-Fetch won't re-search or overwrite it). If pdf2gp can't read a tempo mark off the PDF it defaults to 120 BPM and logs a warning on the Log page — always double-check the BPM field after a PDF import.

**Automatic lyrics**
As soon as the tab and audio are loaded, RS Studio uses the tab's own lyrics if it has them; otherwise it looks them up online (lrclib.net, Genius, lyrics.ovh) and, if only plain text turns up, times it to the singer's voice automatically - word by word: the vocals are separated from the music (demucs) and every word of the lyrics is lined up with the singing (forced alignment), so each word lights up in game when it's sung. Checked against the official Rocksmith vocals of real songs, about 9 in 10 lines start within 0.3 s of Ubisoft's timing. Lines it was unsure about are listed so you can give them a listen on Sync & Verify. Nothing to click - the line under the Lyrics box says what's happening.

**Live Sync & Verify**
Scrolling tab and fretboard over the audio so you can see and hear exactly where your notes land. Nudge bar 1, fine-tune BPM scaling and lyric timing - changes go straight into the build.

**Automatic line-up**
The moment a tab and its audio are both loaded, RS Studio listens to the recording and works out where bar 1 of the tab falls (and fixes the BPM scale if the tab's tempo is slightly off) by matching the tab's notes to the onsets in the audio. Music repeats, so if the notes look right but a whole bar off, use **◀ 1 bar / 1 bar ▶** on Sync & Verify.

**True tuning**
At the same time it checks the tuning: how many cents the recording is off A440 (that becomes the arrangement's tuning pitch), and whether the recording is a half step (or more) away from how the tab is written - e.g. a song played in Eb standard but tabbed in E standard - in which case the strings are retuned to match, frets unchanged. Both values are shown (and editable) under DLC Output Configuration.

**Automatic tones**
Every track's tone starts on **Auto**. RS Studio listens to the recording and looks at how each part is played (power chords, palm mutes, open chords, bends, capo...) to decide whether it should sound clean, overdriven, distorted or acoustic, then borrows the complete tone - amp, cab, pedals and knob settings - from the most alike official Rocksmith part (`tone_library.json`, made from the official songs in the Rocksmith 2014 folder). Lead parts with a solo also get that song's matching solo tone, switched on for each solo and back after it, the way the official charts do it. A track named "Acoustic", "Clean"... or a Guitar Pro "Clean / Overdrive / Distortion Guitar" sound settles the kind of sound by itself. The pick shows in the sidebar and on the Tone page; choose a preset on the Main page to override it.

**Hand positions**
Where the fret hand sits (the highlighted frets on the neck) is picked by a model that learned from every official chart in the Rocksmith 2014 folder (`fhp_model.json`). It looks at each note or chord plus the notes around it - how far they reach, how fast they come, slides, bends, open strings - and places the hand the way Ubisoft's charters did. On parts of songs it never trained on it matches Ubisoft's hand position about 87% of the time on guitar and 82% on bass.

**Song info from Spotify (optional)**
Song names, albums, years and covers come from Apple's iTunes search. If you have Spotify Premium you can connect Spotify instead (Main page, *Song Info from Spotify*): it knows far more songs, and the song's real length helps pick the right YouTube upload. Spotify needs your own free app key - press *How to set it up* - and it stays on your PC (in `%APPDATA%\RS Studio\settings.json`), never in the app or this repo, so everyone sets up their own. The audio still comes from YouTube: Spotify doesn't allow downloading songs.

**Chord names**
Every chord shape gets the name shown above it in game - A5, Am, C/E, Dsus2, E7(no 3)... - written the way the official Rocksmith charts write them and following Ubisoft's Rocksmith Workshop chord-naming rules (learned from the ~30,000 named chords in the official songs, including flats like Db / Gb in songs tuned down a half step). Arpeggio shapes get "-arp" like the official ones.

**CustomsForge posting guidelines**
Builds follow CustomsForge's posting rules where the app can: the file is named *Artist - Song Title - Version* with a numbers-and-one-period version (the Version field on the Main page - raise it for every update you upload), the title loses extras like (feat. X), (Charter's Version), (Multitrack), (Multipitch) or (X's Cover), every build has Dynamic Difficulty, and the log warns when the song is an official Rocksmith song (on-disc, DLC or the Rocksmith 1 import - those can't be posted). Each build also writes *CustomsForge upload info.txt* with what the upload page asks for: year, duration, YouTube preview link, tunings, capo, whammy bar, 5/6-string bass, the featured artist for the Features field, and the file names.

**Practice-sized sections**
Rocksmith's section list and Riff Repeater step through a chart's sections, and in the official charts those are short - mostly 4 or 8 bars. A tab's section markers usually cover a whole verse or chorus, so long ones are cut where the music repeats or changes (a 16-bar verse becomes two or more "verse" sections), and a section led in by pickup notes starts on the pickup, the way Ubisoft does it.

**CustomsForge-ready builds**
Every build follows the CustomsForge charting standards: the first beat on the 10-second mark with two empty count-in measures, ~2 s of silence after the song, a preview starting at the chorus, DLC Builder's ML dynamic difficulty, and your charter name on the chart. It also runs the same checks DLC Builder's "Validate Arrangements" does (issue codes I01-I42 / V01-V03) and lists anything that needs fixing on the Log page.

**Dynamic Difficulty**
The bundled DLC Builder packer (`RSDDC_Build2`) generates beginner/intermediate/expert difficulty tiers for your arrangements automatically as part of the PSARC build — exactly like official DLC. No separate DDC tool or step needed.

**One-click PSARC build**
Packages everything (arrangement XMLs, vocals XML, audio, album art, dynamic difficulty) into a `.psarc` ready to drop into your Rocksmith DLC folder, using the bundled `RSDDC_Build2` packer. If your audio isn't already a `.wem`, RS Studio converts it for you — using a modern Wwise install (2019/2021/2022/2023) if you have one, via the bundled Wwise project templates.

**Bad-tab warning**
With audio loaded, every build checks each part of the tab against its instrument in the recording and says so in the Log: a good match, a tab written in a different key or tuning (and by how many semitones), or a part that isn't what's played on the recording at all - so you know to look for a better tab before charting it.

**Charter's rules too**
After every build the Log also runs the extra rules from [Charter](https://github.com/Lordszynencja/Charter) (the chart editor) that DLC Builder doesn't have - notes outside the hand position, slides that aren't linked, notes ringing into the next phrase, and more.

**Custom lyric font (optional)**
Songs with non-English characters get their own lyric font automatically. To use one for plain English lyrics as well (tighter letter spacing than Rocksmith's built-in font), add `"lyric_font": true` to the song's `.rsstudio.json` project file.

**Themeable UI**
ClipVault's look: six themes (Cotton Candy, Royal Purple, Crimson, Toxic Green, Deep Blue, Lime) plus your own accent colour, picked on the Theme page and saved between sessions.

**Zero-click dependency management**
RS Studio automatically downloads `yt-dlp`, `ffmpeg`, `ffplay`, and the Whisper AI model on first launch — you don't need to install anything manually beyond Python itself.

---

## Requirements

### Python

Python **3.9 or newer** is required (3.11+ recommended).

Download from [python.org](https://www.python.org/downloads/) — make sure to tick **"Add Python to PATH"** during install.

### Python packages

Install with pip:

```
pip install pillow stable-ts faster-whisper
```

For the word-by-word lyric timing also install demucs (it brings torch + torchaudio): `pip install demucs`. The first run downloads the vocal separation model and the ~1.2 GB alignment model. Without it the lyrics are still timed, just less precisely.

`tkinter` is included with standard Python on Windows. If it's missing (some Linux distros strip it), install `python3-tk` via your package manager.

The **PDF tab import** feature needs a few extra packages (`opencv-python`, `pikepdf`, `pdfplumber`, `pdfminer.six`, `pyguitarpro`) — RS Studio installs these automatically the first time you click **📄 Import PDF Tab**, so you don't need to install them up front. For the best lyric OCR (spelling/accents), also install [Tesseract OCR](https://github.com/UB-Mannheim/tesseract/wiki) — this part is optional.

### Bundled tools (auto-downloaded on first launch)

RS Studio will automatically download these into a `tools/` folder next to the app on first run:

- **yt-dlp** — YouTube audio downloader
- **ffmpeg / ffplay** — audio conversion and playback
- **Whisper AI model** (`faster-whisper` / `stable-ts`) — for AI lyric timestamping

You don't need to install these manually. `RSDDC_Build2` (the packer that builds the final `.psarc` and generates Dynamic Difficulty) ships as part of the repo itself, not as a first-run download.

### Optional: Wwise (for building your own `.wem` audio)

RS Studio's packer (`RSDDC_Build2`) needs your song audio as a `.wem` file. If you don't already have one, RS Studio can convert your `.wav` for you, but only if you have a modern Wwise install:

- [Wwise 2019, 2021, 2022, or 2023](https://www.audiokinetic.com/downloads/) installed — provides `WwiseConsole.exe`, found under `Audiokinetic\Wwise 20XX\Authoring\x64\Release\bin`

RS Studio finds it automatically (or via a `WWISEROOT` environment variable) and uses its own bundled Wwise project templates (`wwise_templates/`) to do the conversion — no Custom Song Toolkit or Wwise 2013 template needed.

---

## Installation

1. **Download or clone this repository**

   ```
   git clone https://github.com/YOUR_USERNAME/rs-studio.git
   cd rs-studio
   ```

   Or download the ZIP from the green **Code** button and extract it anywhere.

2. **Install Python dependencies**

   ```
   pip install pillow stable-ts faster-whisper
   ```

3. **Run the app**

   ```
   python gp2rs_studio.py
   ```

   On first launch, RS Studio will automatically download `yt-dlp` and `ffmpeg`/`ffplay` (and the Whisper AI model the first time you use lyric timestamping). This takes about 30–60 seconds depending on your connection.

### Running as a standalone EXE (Windows)

If you'd prefer a single `.exe` you can double-click without needing Python installed, a `build_exe.bat` script is included. It needs `_build_helper.py` (the actual PyInstaller build logic) in the same folder — both are already part of the repo. Run it once from the project folder:

```
build_exe.bat
```

This installs PyInstaller and the other packaging dependencies, then bundles everything into `dist/RS STUDIO.exe`. Full build output is also saved to `build_log.txt` next to the script for troubleshooting.

---

## Quick Start

1. **Load a Guitar Pro file** — click **+ Start New Project** on the splash screen, or drag a `.gp` file onto the window. RS Studio reads the title, artist, BPM, and track layout automatically.

   Don't have a `.gp` file? Click **📄 Import PDF Tab** instead, pick 1-3 Ultimate Guitar print-to-PDF tabs for the song (bass/lead/rhythm), and RS Studio builds and loads a `.gp5` for you.

2. **Fetch audio** — paste a YouTube URL into the **Audio URL** field and click **Auto-Fetch** (or drop your own audio file in). Album art and lyrics are fetched, and the tab is lined up and tuning-checked against the recording, automatically.

3. **Check your settings** — review Title, Artist, Album, Year, Volume, and which tracks are set to Lead / Rhythm / Bass.

4. **Check timing** — open the **Sync & Verify** page and press **▶ Play**. If the notes are a whole bar off use **◀ 1 bar / 1 bar ▶**; for small offsets use the 0.05s / 0.1s / 0.5s nudges. **Lyrics offset** shifts the lyrics on their own.

5. **Build** — click **✓ Build & Export PSARC** (or **⚡ Build** on the main page). RS Studio converts the audio, generates the chart XMLs, applies dynamic difficulty, and packages the `.psarc`.

6. **Install** — copy the `.psarc` into your Rocksmith DLC folder:

   ```
   Steam\steamapps\common\Rocksmith2014\dlc\
   ```

   Launch Rocksmith 2014 Remastered — the song appears in Learn a Song.

---

## File Overview

| File | Purpose |
|------|---------|
| `gp2rs_studio.py` | Main GUI app — this is what you run |
| `gp2rs.py` | Core converter: Guitar Pro → Rocksmith 2014 arrangement XML |
| `gp_convert.py` | Converts older Guitar Pro files (`.gp3`/`.gp4`/`.gp5`/`.gpx`) into the `.gp` format `gp2rs.py` reads |
| `wwise_convert.py` | WAV → WEM audio conversion via a modern Wwise install + bundled `wwise_templates/` |
| `pdf2gp.py`, `staffdet.py`, `tabrec.py` | PDF tab import: turns Ultimate Guitar print-to-PDF tabs into a `.gp5` file (+ `digit_templates.npz` / `sig_templates.npz` template data) |
| `lyrics_align.py`, `lyric_sync.py`, `lyric_font.py` | Lyrics fetching, AI timestamp alignment, and in-game lyric font/timing handling |
| `tone_designer.py` | In-app tone/effects chain editor |
| `tonematch.py`, `tabfeat.py`, `tone_library.json` | Automatic tones: measures the recording and how each part is played, picks clean / overdrive / distortion / acoustic, and borrows the most alike official Rocksmith tone (plus its solo tone) from the library |
| `fhp_model.py`, `fhp_model.json` | Fret-hand positions (anchors): a model learned from the official charts that places the hand for each note and chord |
| `spotify_meta.py` | Optional Spotify song info: your own Spotify login (PKCE, no secret in the app) and the song search |
| `chord_names.py`, `chord_names_data.json` | Chord names for the chord shapes, the way the official charts name them |
| `cf_check.py`, `official_songs.json` | CustomsForge posting guidelines: official-song check, title/version rules, upload-page details |
| `wiki_art.py` | Album covers from the album's Wikipedia article (what CustomsForge asks for) |
| `autosync.py` | Auto-align: finds where bar 1 of the tab is in the recording (and the BPM scale) by matching note onsets |
| `structure.py` | Automatic sections for tabs without section markers: finds where the music changes and repeats, and names the parts from the lyrics (chorus, verse, bridge...) |
| `chord_fingerings.py` | Chord fingerings learned from Rocksmith's own charts (generated table) |
| `truetune.py` | True tuning: measures how many cents the recording is off A440, and whether it's a half step (or more) away from the tab's tuning |
| `cdlc_check.py` | DLC Builder's arrangement validation (issue codes I01-I42, V01-V03), run on every build |
| `glass_ui.py` | ClipVault-style glossy buttons, sidebar and Windows title bar colouring |
| `RSDDC_Build2/` | Bundled DLC Builder-based packer — builds the final `.psarc` and generates Dynamic Difficulty; committed to the repo, not downloaded |
| `_build_helper.py` | PyInstaller build logic used by `build_exe.bat` to produce the standalone `.exe` |

> **Note:** `gp2rs_studio.py` is the actively maintained entry point. The other files are support modules called by the studio and should be kept in the same folder.

---

## Troubleshooting

**No audio after Auto-Fetch**
Make sure `yt-dlp.exe` and `ffmpeg.exe` are present in the `tools/` folder next to the app. RS Studio downloads them automatically, but if there was a network error on first launch you can grab them manually from [yt-dlp releases](https://github.com/yt-dlp/yt-dlp/releases) and [ffmpeg.org](https://ffmpeg.org/download.html).

**Wrong song fetched from YouTube**
Paste a direct YouTube URL (e.g. `https://www.youtube.com/watch?v=...`) into the Audio URL field before clicking Auto-Fetch.

**Build failed**
Check the **Log** page for the exact error. Common causes: `RSDDC_Build2.exe` missing (should already be bundled — re-download the repo/exe if it's gone), bad audio format, or no arrangements selected.

**Lyrics not showing in-game**
Make sure the `.lrc` file path is set in the Lyrics field on the Main page before building.

**Volume too loud in-game**
Lower the Volume field (e.g. `-12` instead of `-8`) and rebuild.

**Lyrics are wrong or missing**
Clear the Lyrics box to make RS Studio look them up again, or drop your own `.txt` / `.lrc` in it - a `.txt` is timed to the vocals automatically.

**CDLC doesn't appear in Rocksmith**
Make sure you have the CDLC enabler (D3DX9 patch) installed. Without it Rocksmith won't load custom songs.

**PDF import produced a bad or empty chart**
Make sure the PDF is Ultimate Guitar's own print-to-PDF export (not a scan or another site's tab) and that it's named clearly (e.g. `song-bass.pdf`). Check the Log page for per-file stats and any `warn measure N` lines — those measures were approximated because of ornaments the tool can't fully read (grace notes, slides, hammer-ons/pull-offs, strum arrows).

**PDF import has the wrong tempo**
If pdf2gp couldn't OCR a tempo mark off the PDF, it defaults to 120 BPM and logs a `WARNING` on the Log page — that default is almost never the song's real tempo. Fix it in the BPM field on the Main page, or load audio and click **Auto ↺** on the Sync page to rescale it to match.

---

## Credits

Songs are built with the [Rocksmith2014.NET](https://github.com/iminashi/Rocksmith2014.NET) libraries (the code behind [DLC Builder](https://github.com/iminashi/Rocksmith2014.NET/releases)), thanks to the incredible work of the Rocksmith modding community. RS Studio does not use the old Custom Song Toolkit.

AI transcription powered by [OpenAI Whisper](https://github.com/openai/whisper) via [faster-whisper](https://github.com/guillaumekln/faster-whisper) / [stable-ts](https://github.com/jianfch/stable-ts).

Lyrics sourced from [lrclib.net](https://lrclib.net) and [Genius](https://genius.com).

📺 **[YouTube → @Ynziepoo](https://www.youtube.com/@Ynziepoo)**
