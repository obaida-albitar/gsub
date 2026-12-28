# Gsub

A modern subtitle editor for the GNOME desktop, built with GTK 4 and
libadwaita. Gsub makes it easy to edit, translate, transform, and proofread
SRT, ASS/SSA, and WebVTT (`.vtt`) subtitle files — with a libmpv video preview,
a precise timeline with an optional audio waveform, a visual editor for ASS
override tags, and a built-in subtitle translation workflow.

> **Note:** This project was mainly vibe-coded. Contributions, bug reports, and
> feedback are very welcome as the code matures.

## Screenshots

**Home screen** — quick **Start Editing** and **Batch Operations** cards with
your **Recent Files** history:
![Home screen](screenshots/1.png)

**Editor with live video preview & waveform timeline** — subtitle list on the
left, your subtitles rendered over the video by libmpv, a zoomable timeline
with an optional audio waveform and draggable subtitle regions, and the editing
panel below:
![Editor with live video preview and waveform timeline](screenshots/2.png)

**Visual ASS override-tag editing** — the list and editor show clean, readable
text while override `{…}` tag blocks are exposed in the **Formatting** expander
as structured controls (3×3 alignment grid, position, font, size, alpha,
colours, move, fade, …) alongside live readability stats:
![Visual ASS override-tag editing](screenshots/3.png)

**Subtitle Quality Check & proofreading** — persistent proofreading panel
beside the editor with issue-type filters, live readability warnings, and
previewable undoable quick-fixes:
![Subtitle Quality Check with live fix preview](screenshots/4.png)

**Batch operations** — apply time shifts, format conversion, Find & Replace,
resolution updates, style assignment, and style property edits across multiple
files with modified-file badges and multi-file undo/redo:
![Batch operations across multiple subtitle files](screenshots/5.png)

## Features

### Editing & Formats
- **SRT, ASS/SSA & WebVTT (`.vtt`) support** — full parsing and serialization
  for all three formats (including full SSA v4 `[V4 Styles]`, `TertiaryColour`,
  `AlphaLevel`, `Marked=0`, and alignment mapping), with lossless ASS
  round-trip preservation of `Comment:` lines, `[Fonts]`, `[Graphics]`,
  `[Aegisub Extradata]`, high-resolution font sizes, and override tags.
- **Direct format creation & conversion** — create SRT, ASS, SSA, or WebVTT
  files directly from the **New Format** menu (`Ctrl+N` defaults to your
  configured format), or convert between formats via **Convert Format** while
  translating HTML/ASS styling cleanly.
- **Encoding auto-detection & manual override** — auto-detects UTF-8 (with or
  without BOM), UTF-32 LE/BE, UTF-16 LE/BE, and non-Western encodings
  (Windows-1256 Arabic, Windows-1251 Cyrillic, Shift-JIS, GBK, …) via
  `charset-normalizer` before `cp1252` fallback. Use **Reopen with Encoding…**
  or **Export with Encoding…** whenever an explicit encoding is needed.
- **Undo/redo with feedback** — every edit goes through a command stack with
  configurable text undo coalescing; a toast names what was undone or redone.
- **Save protection & recovery** — Save/Discard/Cancel protects unsaved work
  when opening or creating a document, extracting a track, closing the app,
  or removing batch files. Background recovery copies can restore unsaved
  editor and batch documents after an unexpected exit. Subtitle saves use
  atomic replacement to protect the previous file if a write fails.
- **ASS cue metadata & multi-cue editing** — edit ASS `Layer`,
  `Actor / Speaker`, and `Effect` alongside `Cue Style` and margins; select
  multiple cues to edit shared style, metadata, and margins together or move
  selected rows as a group.
- **Visual ASS override-tag editor & SRT/VTT toolbar** — the subtitle list and
  text editor show clean text while `{…}` blocks (including nested `\t(...)`
  tags and case-insensitive tag names) are edited through structured widgets:
  font, size, bold/italic/underline/strikeout, `\an` alignment grid, all five
  colour tags, `\alpha`/`\1a`–`\4a` alpha, `\pos`, `\move`, `\fad`, `\fscx`/
  `\fscy`, `\frx`/`\fry`/`\frz`, blur, border, shadow, and **Custom Tag…**
  with raw syntax validation. Right-clicking selected text in ASS offers
  **Wrap selection** mode in **Add Formatting**, and mid-line tag blocks show
  non-mutating visual anchors in the text buffer. SRT and WebVTT cues expose
  a compact **Bold (`<b>`)**, **Italic (`<i>`)**, **Underline (`<u>`)**, and
  **Color (`<font>`)** formatting bar.
- **Subtitle quality checks & quick-fixes** — review reading speed, line
  length/count, empty cues, duration, overlaps, and small gaps for SRT,
  ASS/SSA, and WebVTT. A persistent proofreading panel stays beside the
  editor with issue-type filters, next/previous navigation, session-local
  ignored warnings, live threshold warnings on the editor's **Readability**
  row, and previewable undoable **Preview Fix** / **Apply Fix** actions for
  all 9 check types.
- **Split, merge, rebalance & text transforms** — split at the text cursor
  (`Ctrl+Shift+K`), merge adjacent selected cues (`Ctrl+M`), rebalance text
  (`Ctrl+Shift+B`, configurable line count), or use the **Transform Text**
  submenu (`UPPERCASE`, `lowercase`, `Title Case`, `Sentence case`, **Strip
  Formatting Tags**, **Strip SDH Annotations**, and **RTL / BiDi** helpers:
  **Fix RTL Punctuation**, **Wrap as RTL**, **Wrap as LTR**, and **Strip BiDi
  Controls**).
- **Inline spell checking** — live red-underline spell checking in the subtitle
  text editor powered by system Enchant / Hunspell dictionaries (with
  markup-aware tokenization that skips ASS `{…}` blocks, `\N`/`\n`/`\h`
  escapes, HTML tags, URLs, and emails). Right-click misspelled words for
  replacement suggestions, **Add to Dictionary** (persisted to your personal
  dictionary), or **Ignore** for the current session.
- **RTL / BiDi editing helpers & ASS RTL layout** — compact **Auto / LTR /
  RTL** direction toggles and an **Insert RLM** (`U+200F`) button in the editor
  toolbar keep Arabic, Hebrew, and mixed-direction subtitles cleanly aligned
  even when wrapped in SRT/VTT HTML tags, alongside formatting-aware **RTL /
  BiDi** transform actions. For ASS/SSA documents, Gsub also automatically sets
  style `Encoding = -1` (undoably) when editing mid-line tags on RTL cues,
  switching tagged RTL cues to another style, converting RTL SRT/VTT files to
  ASS/SSA, creating new ASS/SSA styles, or translating into RTL languages.
- **Timing utilities** — shift timings (`Both`, `Start Only`, or `End Only`),
  run **Change Framerate / Stretch Time…** (FPS conversion or linear scaling),
  **Resolve Overlaps**, **Enforce Minimum Gap**, **Snap End to Next Start**,
  and **Sort by Start Time**.
- **Find and replace** — search in **Visible Text**, **Raw Text / Tags**,
  **Style**, **Actor**, or **Effect** with literal or **Regex** patterns
  (including capture-group backreferences), **Match case**, **Whole words**,
  live **Selection only** tracking, in-editor match highlighting, and one-step
  undoable **Replace All**. Quick Find (`Ctrl+F`) uses format-aware visible
  text and centers snippets around long-line matches.
- **Semantic style inputs & Styles dialog** — Alignment as a 3×3 position grid,
  BorderStyle and Encoding as named dropdowns (with custom-value fallback),
  **Duplicate Style**, inline error banners, live alignment/scale preview, and
  `PlayResX`/`PlayResY` editing in **Script Info…**.
- **Compatibility checks** — checks ASS/SSA and SRT/VTT documents (undefined
  styles, inverted durations, missing `PlayResX`/`PlayResY`, inline colours,
  `\move` bounds, nested `\t(...)` tags, stray SRT tags, and Pango font
  coverage respecting bold/italic and inline `\fn`), with click-to-jump
  navigation, single-click **Fix**, and undoable **Fix All**.

### Subtitle Translation
- **Persistent Translation panel (`Ctrl+Alt+T`)** — opens beside the editor
  with live progress and cancellation, **Retry Failed**, scope selection
  (**All Subtitles**, **Selected Subtitles**, **Untranslated Only**, **Failed
  Only**), multi-line checkbox selection (**All** / **None**) and subtitle-list
  **Translate Selected…**, single-cue translation, and cue-status filters
  (**All**, **Untranslated**, **Translated**, **Edited**, **Failed**,
  **Skipped**). Expand **Options & Context** to provide custom instructions, a
  `source = target` glossary, DeepL formality, **Skip Comment lines**, and
  automatic **RTL punctuation & ASS encoding polish**.
- **Multiple translation providers** — supports **OpenAI-Compatible** endpoints
  (with presets for **OpenAI**, **Ollama (Local)**, **LM Studio (Local)**,
  **OpenRouter**, **DeepSeek**, and **Custom Endpoint**), **Google Gemini**,
  **DeepL** (Free & Pro API with XML tag preservation and formality options),
  **LibreTranslate** (self-hosted or hosted), and **Google Translate (Free)**.
- **Markup-preserving translation & RTL polish** — protects ASS `{…}` override
  tags, `\N`/`\n`/`\h` escapes, SRT HTML tags, and WebVTT
  `<v>`/`<c>`/`<lang>`/timestamp tags behind XML-safe placeholders before
  translating, applies RTL punctuation polish for right-to-left target
  languages, and automatically enables ASS style `Encoding = -1` when RTL lines
  contain inline tags.
- **Smart Original Reference card** — appears per-cue above the editor text box
  for translated, edited, failed, or skipped cues (or for all matched cues when
  an external reference subtitle is loaded), displaying status pills, **Copy
  Original Text**, **Translate This Subtitle** (re-translate), **Revert to
  Original**, and an inline **×** (**Hide Original Reference**) button —
  recoverable anytime via the Translation panel's reference toggle button,
  **Show Original Reference** in the Editor menu, or `Ctrl+Alt+R` — with
  scrollable height clamping for long cues.
- **External reference & translated export** — use **Load Reference…**
  (**Load Reference Subtitle…**) to compare against an external subtitle file,
  **Clear Ref** to reset reference state, and **Export Copy…** / **Export
  Translated Copy…** to save a translated copy with a suggested
  language-tagged filename.
- **Secure API key storage** — resolves keys from environment variables
  (`OPENAI_API_KEY`, `GEMINI_API_KEY`, `DEEPL_API_KEY`,
  `LIBRETRANSLATE_API_KEY`) or stores them in the system keyring (`libsecret`)
  with an atomic `0600` fallback `secrets.json` file; API keys are never
  written to `config.json`.

### Batch Operations & Preferences
- **Batch operations** — load files of the same format (including combined
  ASS + SSA batches) with duplicate-path protection, **All** / **None**
  selection buttons, **Open in Editor** context action, auto-selected style
  properties and resolution rows when edited, and view-scoped shortcut
  isolation. Apply **Time Shift**, **Format Conversion** (SRT, ASS, SSA,
  WebVTT), **Find & Replace…**, **Translate Subtitles…** (with live per-file
  progress, partial-failure **Retry Failed**, and missing-key **Configure…**
  shortcut), **Resolution**, **Assign Style**, and **Style Properties** with
  multi-file atomic undo/redo (`Ctrl+Z` / `Ctrl+Shift+Z`) and
  overwrite/conflict-protected **Save Selected** and **Save Selected As…**.
- **Preferences (`Ctrl+,`)** — unified GNOME Preferences dialog organized into
  5 tabs: **General**, **Editor**, **Playback**, **Quality**, and
  **Translation** (Appearance color scheme — **Follow System**, **Light**, or
  **Dark**; default new format; default encoding; recent files limit; crash
  recovery interval; text undo merge window; live quality warnings; inline
  spell checking and dictionary language; ASS defaults; waveform/snap/
  auto-follow defaults; volume/speed/scale; quality limits; translation
  provider, presets, endpoint/model settings, secure API key management,
  **Test Connection**, default source/target languages, batch size, request
  timeout, DeepL formality, skip ASS Comment lines, and automatic RTL / BiDi
  polish; plus **Reset to Defaults**).
- **Home screen & recent files** — quick **Start** and **Start Batch** cards,
  **Recent Files** history with **Clear Recent** (also in the Editor menu),
  drag-and-drop file loading, and **Home Screen** back-navigation
  (`Ctrl+Shift+H`) without discarding open work.

### Video, Timeline & Extraction
- **Video preview & controls** — libmpv-powered rendering with click-to-play/
  pause, visible frame-step buttons, mute toggle (persisted volume/mute),
  subtitle visibility toggle, speed indicator pill, FPS / resolution / frame
  readout, inline media error banner, and automatic MKV font attachment
  extraction (`sub_fonts_dir`) for embedded ASS styles.
- **Precise timeline** — click or drag to scrub; arrow keys nudge by
  0.1 s / 5 s; `,` and `.` step one frame; `Ctrl+J` seeks to the selected
  line; proportional smooth-scroll seeking; visible zoom-out/reset/zoom-in
  buttons and horizontal scrollbar (`Ctrl + Scroll` zooms around the pointer);
  playhead auto-follow; edge/playhead snapping (`Shift` temporarily bypasses
  snapping); cue labels on regions; multi-select highlight and `Ctrl + Drag`
  group moves; and 10 ms centisecond quantization for ASS/SSA cues.
- **Go to Timestamp (`Ctrl+G`)** — click the current-time readout or press
  `Ctrl+G` to jump by `h:m:s`, `m:s`, or decimal seconds.
- **Optional waveform** — toggle an audio wave under the timeline (off by
  default); peaks decode in the background via PyAV (with an `ffmpeg` fallback),
  display progress/availability feedback, auto-normalize quiet audio, and
  enforce bounded memory/disk LRU caches.
- **Time & create from the playhead** — **Set Start** (`Ctrl+Alt+S`),
  **Set End** (`Ctrl+Alt+E`), **Create Subtitle at Playhead** (`Ctrl+Alt+N`),
  or `Shift + Drag` directly on the timeline to draw a new cue.
- **Cue playback & looping** — `Ctrl+Alt+P` plays the selected cue once with
  context and pauses at its end; `Ctrl+Alt+L` loops it or stops the loop.
- **Playback sync** — while the video plays, the subtitle list highlights and
  scrolls to the current line without stealing your selection.
- **Subtitle track extraction** — extract text subtitle tracks (SRT, ASS/SSA,
  WebVTT, and MP4 `mov_text`/`tx3g`) via PyAV with an `ffprobe`/`ffmpeg`
  fallback while filtering out non-extractable bitmap tracks.

### Integration
- **Multi-file launch & file-manager integration** — Gsub registers for SRT,
  ASS, SSA, WebVTT, and common video formats (`Exec=gsub %F`). Launching with
  a video + subtitle pairs them in the Editor; launching with multiple
  subtitles opens them directly in Batch mode.
- **Unified track selection (`Ctrl+Shift+T`)** — pick audio (including
  **None / Mute**) and subtitle tracks and extract text subtitle tracks for
  editing.
- **Keyboard-first & i18n-ready** — a complete shortcuts dialog (`Ctrl+?`)
  driven by `gsub/shortcuts.py`, plus full gettext localization support
  (`po/`).

## Dependencies

### System libraries and tools

- `libadwaita-1` >= 1.8
- `gtk4` >= 4.14
- `glib-2.0`
- `blueprint-compiler` (compiles the `.blp` UI templates)
- `glib-compile-resources` (bundles the UI into a gresource)
- `gettext` (`xgettext` / `msgfmt`, for building translations via Meson or `make pot`)
- `libmpv` (powers video playback and subtitle rendering)

### Python packages

Installed automatically from `pyproject.toml`/`requirements-dev.txt`:

- `PyGObject` >= 3.42
- `pycairo` >= 1.20
- `python-mpv` >= 1.0 (runtime binding for libmpv)
- `PyOpenGL` >= 3.1
- `av` >= 11.0 (bundles FFmpeg for extraction; no system FFmpeg needed)
- `charset-normalizer` >= 3.0

## Installation

### Option A — Flatpak bundle (no build needed)

Download the latest `gsub-v*.x86_64.flatpak` bundle from the
[releases page](https://github.com/obaida-albitar/gsub/releases) and install
it with:

```bash
flatpak install --user gsub-v1.0.x86_64.flatpak
```

Launch **Gsub** from the app grid, or run `flatpak run io.github.obaidaalbitar.gsub`.
The bundle bundles everything (GTK, libadwaita, libmpv, FFmpeg), so no system
dependencies are required.

> **Troubleshooting:** if GNOME Software reports
> `Remote listing for local-gsub not available; server has no summary file`,
> you have a stale local Flatpak remote (e.g. `file://.../flatpak-repo` that
> was deleted by `make clean-flatpak`). The bundle install needs no remote,
> so remove it with `flatpak remote-delete --user local-gsub` (or
> `make flatpak-remote-delete`), then run `flatpak update --user --appstream`.

### Option B — From source with meson (system install)

```bash
meson setup build
meson compile -C build
meson install -C build
```

This installs the app, compiled translations (`po/`), its icon, the desktop
file, and refreshes the icon and desktop caches.

### Option C — Editable install with pip / Makefile

```bash
pip install -e .
make build-resources      # compiles .blp -> .ui and bundles the gresource
make install              # installs desktop file + icon under ~/.local
```

Or simply run `make install`, which performs both steps (plus the desktop/icon
install). After installation, launch **Gsub** from the GNOME app grid or run:

```bash
gsub
```

You can also open files directly:
- `gsub path/to/subtitle.srt` (or `.ass`, `.ssa`, `.vtt`)
- `gsub path/to/video.mkv`
- `gsub path/to/video.mkv path/to/subtitle.ass` (video + subtitle in Editor)
- `gsub sub1.srt sub2.srt` (multiple subtitles in Batch mode)

## Usage

1. Launch Gsub, press **Start**, or pick a file from **Recent Files** (or drop
   files onto the window).
2. Create a new SRT, ASS, SSA, or WebVTT file or open an existing one. Use
   **Reopen with Encoding…** if a legacy file needs a specific codepage.
3. Edit cues, ASS `Layer`/`Actor`/`Effect`, styles, and override tags in the
   editor panel; right-click underlined words for spelling suggestions or use
   the **Auto / LTR / RTL** direction toggle, **Insert RLM**, and **Transform
   Text → RTL / BiDi** helpers for right-to-left subtitles.
4. Load a video to preview subtitles live (including embedded MKV fonts),
   time lines on the timeline (`Set Start`, `Set End`, `Ctrl+Alt+N`, or
   `Shift + Drag`), and optionally extract embedded text subtitle tracks.
5. Use **Translate Subtitles** (`Ctrl+Alt+T`) to translate all, selected,
   untranslated, or failed cues while preserving formatting tags, review
   changes against the **Original Reference** card (`Ctrl+Alt+R`), or export a
   translated copy (**Export Translated Copy…**).
6. Use **Subtitle Quality Check** (`Ctrl+Shift+Q`) and the Compatibility panel
   for proofreading, quick fixes, and **Fix All**.
7. Switch to **Batch** for bulk shifts, format conversion, Find & Replace,
   **Translate Subtitles…**, resolution changes, and style assignment across
   multiple files.
8. Open **Preferences…** (`Ctrl+,`) to switch Appearance (**Follow System**,
   **Light**, **Dark**), configure inline spell checking and translation
   providers/API keys, adjust defaults and quality thresholds, or **Reset to
   Defaults**.

Try the [editing test files and guided exercises](examples/README.md) to test
quality checks, split/merge/rebalance, replacement, and multi-file undo/redo.

### Translating subtitles

- **Ctrl+Alt+T** opens the persistent **Translation** panel beside the editor
  (or right-click selected rows in the subtitle list and choose **Translate
  Selected…**). Pick a provider, source/target languages, and scope (**All
  Subtitles**, **Selected Subtitles**, **Untranslated Only**, or **Failed
  Only**), optionally expand **Options & Context** for custom instructions, a
  `source = target` glossary, DeepL formality, **Skip Comment lines**, or
  **RTL punctuation & ASS encoding polish**, and click **Translate** (every
  translation run applies as a single undoable step).
- **Reviewing with the Original Reference card**: after translating — or after
  loading an external file via **Load Reference…** — the read-only **Original
  Reference** card appears above the editor text box for cues with reference
  context, showing a status pill (`Translated`, `Edited`, `Failed`, `Skipped`)
  plus **Copy Original Text**, **Translate This Subtitle** (single-cue
  re-translate), **Revert to Original**, and **×** (**Hide Original
  Reference**). Toggle visibility anytime with **Ctrl+Alt+R**, the Translation
  panel's reference button, or **Show Original Reference** in the Editor menu.
- **Exporting & batch translation**: use **Export Copy…** / **Export Translated
  Copy…** to save the translated subtitles under a language-tagged filename
  without overwriting the source file. In **Batch** mode, click **Translate
  Subtitles…** to translate multiple selected files with per-file progress,
  **Retry Failed** on partial failures, and multi-file atomic undo/redo.
- **API keys & connection checks**: configure providers, endpoints, models, and
  API keys under **Preferences → Translation** (or click **Configure Key…** /
  **Configure…** when prompted) and use **Test Connection** to verify
  reachability before translating.

### Proofreading and text editing

- **Ctrl+Shift+Q** opens **Subtitle Quality Check** in the subtitle-list pane,
  keeping the editor and video available. Close the panel to return to the
  list; reopening it preserves ignored issues for the same document.
  Expand **Quality Limits** (or edit them in **Preferences…**) to change the
  thresholds or disable overlap warnings for intentional overlaps. ASS
  overlap/gap checks compare events within the same style and layer; comment
  and drawing-only events are excluded from readability checks.
- Filter by issue type and use the arrow buttons to move through issues.
  **Ignore Issue** dismisses that exact warning for this review session;
  editing the cue or changing the relevant limit makes it eligible again.
  **Reset Ignored** restores ignored warnings. Click **Preview Fix** then
  **Apply Fix** to preview and undoably fix line length/count, reading speed,
  overlaps, small gaps, short/long/invalid durations, or empty subtitles.
- **Ctrl+H** opens Find and Replace. **Selection only** updates dynamically as
  you select subtitles. Search **Visible Text**, **Raw Text / Tags**,
  **Style**, **Actor**, or **Effect** using literal text or **Regex** (with
  backreferences). Replacements in **Visible Text** preserve formatting at the
  match start; ASS replacement text supports `\N`/`\n` line breaks, `\h`
  nonbreaking spaces, and balanced `{...}` tag blocks.
- **Ctrl+Shift+K** splits a cue at the text cursor. A video playhead inside the
  cue supplies the split time; otherwise timing is divided in proportion to
  the text. Place the cursor between nonempty halves.
- **Ctrl+M** merges adjacent selected cues. ASS cues must share their style,
  speaker, layer, margins, effect, and positioning to preserve their appearance.
- **Ctrl+Shift+B** rebalances selected text using the configured maximum
  characters per line. Words remain intact, so unusually long text can still
  exceed the preferred limit. Split/merge reject ASS drawing, karaoke, and
  timed effects that would need manual retiming.

In the batch view, **Ctrl+Z** and **Ctrl+Shift+Z** use the batch history; in
the editor, they use the editor history. Undo/redo changes documents in memory;
use **Save Selected** or **Save Selected As…** to write the result for checked
files. Adding files preserves batch history, and removing a file only clears
history if that file was modified by commands in the stack.

### Saving and recovery

Save prompts wait for a successful save before continuing. Cancelling Save As
or encountering a write error keeps the document open. When closing the app,
**Save All** includes every unsaved batch file, including unchecked files.
Tracks extracted for editing start as unsaved documents, so saving asks for a
permanent output location. Batch **Save Selected As…** also verifies dirty
editor conflicts and asks before overwriting existing files on disk.

Recovery copies are separate from the original subtitle files. Changes are
saved to recovery after a short idle delay, with a periodic check configured
in **Preferences…** (default 10 seconds). On the next launch, choose
**Restore** to bring unsaved documents back into the editor/batch view,
**Discard Recovery Copies** to remove them, or **Later** to keep them for
another launch. Current work continues to receive its own recovery copies when
an older session is deferred. Recovery restores document content; undo history
starts fresh. Use Save or Save As to write the restored work to a subtitle file.

## Development

Clone the repository and install the development dependencies:

```bash
pip install -r requirements-dev.txt
```

Build the UI resources (needed to run the app from the source tree):

```bash
make build-resources
```

Run the application from the source tree:

```bash
python -m gsub.main
```

### Translations (`i18n`)

Translatable strings live in Python modules listed in `po/POTFILES.in` and in
Blueprint templates under `data/blueprints/*.blp`.

To regenerate the translation template `po/gsub.pot`:

```bash
make pot
```

To add a translation, add its locale code to `po/LINGUAS`, initialize
`po/<lang>.po` from `po/gsub.pot` with `msginit`, translate the entries, and
build/install with Meson (`meson setup build && meson compile -C build`).

### Running the tests

The test suite uses `pytest` and covers the parsers, models, command stack,
converters, extractors, preferences, widgets, and the main window.

```bash
pip install -r requirements-dev.txt
pytest
```

Generate an HTML coverage report with:

```bash
pytest --cov=gsub --cov-report=html
xdg-open htmlcov/index.html
```

See [`tests/README.md`](tests/README.md) for details on the test layout,
markers, and fixtures.

## Project structure

```
gsub/
├── data/                 # desktop file, icon, gresource manifest, blueprints
│   └── blueprints/       # GTK Blueprint UI templates (.blp)
├── po/                   # gettext translation template, POTFILES.in, LINGUAS
├── screenshots/          # screenshots used in this README
├── gsub/                 # application source
│   ├── commands/         # undo/redo command pattern
│   ├── converters/       # format conversion (SRT, ASS/SSA, WebVTT)
│   ├── extractors/       # subtitle & MKV font extraction from video
│   ├── models/           # data models (TimeCode, SubtitleEntry, …)
│   ├── parsers/          # SRT / ASS / SSA / WebVTT parsers + encoding detection
│   ├── translation/      # translation providers, markup protection, session/service, secret storage
│   └── widgets/          # GTK widget glue
├── tests/                # pytest suite
├── CHANGELOG.md          # release history
├── pyproject.toml        # package metadata and dependencies
├── setup.py              # pip/setuptools build
└── meson.build           # system (meson) build
```

## License

Gsub is free software, released under the **GNU General Public License v3.0 or
later**. See the [`LICENSE`](LICENSE) file for the full text.
