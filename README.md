# Gsub

A modern subtitle editor for the GNOME desktop, built with GTK 4 and
libadwaita. Gsub makes it easy to edit, transform, and proofread SRT and
ASS/SSA subtitle files — with a libmpv video preview, a precise timeline
with an optional audio waveform, and a visual editor for ASS override
tags.

> **Note:** This project was mainly vibe-coded. Contributions, bug reports, and
> feedback are very welcome as the code matures.

## Screenshots

**The home screen**:
![Home screen](screenshots/1.png)

**The timeline** — precise seeking with an optional audio waveform (off by
default); subtitle regions are drawn on the timeline and can be dragged to
retime a line or stretched by their handles to change its duration:
![Waveform timeline](screenshots/4.png)

**Visual override-tag editing** — the list shows clean, readable text while
the leading `{…}` tag block is exposed in the Formatting expander as proper
controls (font, size, colours, position, …):
![Visual tag editing](screenshots/3.png)

**The editor with live video preview** — subtitle list on the left, your
subtitles rendered over the video by libmpv, and the editing panel below:
![Editing with video preview](screenshots/2.png)

## Features

### Editing
- **SRT & ASS/SSA support** — full parsing and serialization for both formats,
  including byte-exact round-trip fidelity for ASS override tags and section
  metadata.
- **Undo/redo with feedback** — every edit goes through a command stack; a
  toast names what was undone or redone.
- **Save protection & recovery** — Save/Discard/Cancel protects unsaved work
  when opening or creating a document, extracting a track, closing the app,
  or removing batch files. Background recovery copies can restore unsaved
  editor and batch documents after an unexpected exit. Subtitle saves use
  atomic replacement to protect the previous file if a write fails.
- **Subtitle quality checks** — review reading speed, line length/count,
  empty cues, duration, overlaps, and small gaps for both SRT and ASS/SSA.
  A persistent proofreading panel stays beside the editor, with issue-type
  filters, next/previous navigation, and session-local ignored warnings.
  Limits are configurable and remembered; selecting an issue jumps to its
  subtitle and seeks the loaded video. Preview and apply an undoable text
  rebalance fix for line-length/count issues. The editor shows live characters
  per second and characters per line.
- **Split, merge, and rebalance** — split at the text cursor, merge adjacent
  selected cues, or balance text over two lines while preserving formatting.
  Each operation is one undo step.
- **Find and replace** — preview literal text replacements, match case or
  whole words, and restrict changes to selected cues. Replace one or all
  matches without changing formatting tags; Replace All is one undo step.
- **Visual ASS override-tag editor** — the subtitle list and text editor show
  clean text while `{…}` blocks are edited through proper widgets: font, size,
  bold/italic/underline/strikeout, all five colour tags, `\pos`, blur, border
  and shadow. Complex tags (`\t`, `\clip`, …) stay editable as raw text.
- **Semantic style inputs** — Alignment as a 3×3 position grid, BorderStyle
  and Encoding as named dropdowns (with a custom-value fallback), in both the
  styles dialog and the batch editor.
- **Batch operations** — shift timings, change ASS/SSA resolution, and edit
  style properties across files of the same format. Applying operations has
  its own undo/redo history, with one step covering all affected files.
- **Subtitle extraction & conversion** — pull subtitle tracks out of video
  files (via PyAV, with an ffprobe/ffmpeg fallback) and convert between
  formats.
- **Encoding detection** — best-effort auto-detection of non-UTF-8 subtitle
  encodings (cp1252, Shift-JIS, …) with a stdlib fallback.
- **Compatibility checks** — a panel flags common ASS problems (invisible
  text, renderer-dependent tags, `\pos` out of bounds, …) with one-click
  fixes.

### Video & timing
- **Video preview** — a libmpv-powered player renders your subtitles over the
  video so you can check timing and appearance live.
- **Precise timeline** — click or drag to seek; arrow keys nudge by
  0.1 s / 5 s; `,` and `.` step one frame; Ctrl+J seeks to the selected
  line. Ctrl+scroll zooms around the pointer for finer placement. The
  playhead follows the decoded video frame after seeking.
- **Go to Timestamp** — click the current-time readout or press Ctrl+G to
  enter a position as hours/minutes/seconds, minutes/seconds, or decimal
  seconds. Invalid or out-of-range values leave playback unchanged. Seeking
  preserves whether playback is running or paused; the readout shows the
  actual frame position, which may differ slightly from the requested time.
- **Optional waveform** — toggle an audio wave under the timeline (off by
  default); peaks are decoded from the selected audio track in the background
  and cached for instant reopening.
- **Retiming on the timeline** — drag a subtitle's region to move it, or grab
  its edge handles to change its start/end; every drag is one undoable
  command.
- **Time from the playhead** — use **Set Start** or **Set End** below the
  timeline (Ctrl+Alt+S or Ctrl+Alt+E). Each updates the selected cue as one
  undo step. Invalid durations are rejected and ASS/SSA changes respect
  centisecond precision.
- **Cue playback & looping** — Ctrl+Alt+P plays the selected cue once and
  pauses at its end; Ctrl+Alt+L loops it or stops the loop. The player's cue
  menu provides adjustable lead-in/out and playback speed, remembered across
  sessions. Changing the selected cue or document ends the preview.
- **Playback sync** — while the video plays, the subtitle list highlights and
  scrolls to the current line without stealing your selection.

### Integration
- **Open videos from the file manager** — Gsub registers as a handler for
  common video types; opening one launches straight into the editor and
  offers to extract embedded subtitle tracks.
- **Unified track selection** — one dialog picks audio and subtitle tracks
  and can extract a subtitle track for editing.
- **Keyboard-first** — a complete shortcuts dialog (Ctrl+?) driven by a
  single shortcut table shared with the actual key bindings.

## Dependencies

### System libraries and tools

- `libadwaita-1` >= 1.8
- `gtk4` >= 4.14
- `glib-2.0`
- `blueprint-compiler` (compiles the `.blp` UI templates)
- `glib-compile-resources` (bundles the UI into a gresource)
- `libmpv` (powers video playback and subtitle rendering)

### Python packages

Installed automatically from `setup.py`/`requirements-dev.txt`:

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
flatpak install --user gsub-v0.8.x86_64.flatpak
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

This installs the app, its icon, the desktop file, and refreshes the icon and
desktop caches.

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

You can also open files directly: `gsub path/to/subtitle.srt` or
`gsub path/to/video.mkv` (or via **Open With** in your file manager).

## Usage

1. Launch Gsub, press **Start**, and create a new file or open an existing one
   from the editor (or pass a file path as an argument).
2. Edit entries, adjust timings, and tweak ASS styles in the editor panel.
3. Load a video to preview subtitles live, time lines precisely on the
   timeline, and optionally extract embedded subtitle tracks for editing.
4. Use the batch operations panel for bulk changes across styles or files.
5. Save your work — every change is undoable/redoable.

Try the [editing test files and guided exercises](examples/README.md) to test
quality checks, split/merge/rebalance, replacement, and multi-file undo/redo.

### Proofreading and text editing

- **Ctrl+Shift+Q** opens **Subtitle Quality Check** in the subtitle-list pane,
  keeping the editor and video available. Close the panel to return to the
  list; reopening it preserves ignored issues for the same document.
  Expand **Quality Limits** to
  change the thresholds or disable overlap warnings for intentional overlaps.
  ASS overlap/gap checks compare events within the same style and layer;
  drawing-only events are excluded from readability checks.
- Filter by issue type and use the arrow buttons to move through issues.
  **Ignore Issue** dismisses that exact warning for this review session;
  editing the cue or changing the relevant limit makes it eligible again.
  **Reset Ignored** restores ignored warnings. For line-length/count problems,
  **Preview Rebalance Fix** shows before/after text before **Apply Rebalance**;
  Ctrl+Z undoes the fix. Very long text may still need manual shortening or
  splitting, and timed ASS effects are left for manual editing.
- **Ctrl+H** opens Find and Replace. **Selection only** uses the cues selected
  when the dialog opens. Search matches literal text, including across inline
  formatting; replacements use the formatting at the start of the match.
  ASS replacement text supports `\N`/`\n` line breaks and `\h` nonbreaking spaces.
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
use **Save Selected** to write the result for checked files. Adding files
preserves batch history. Removing files clears it so history cannot change
files no longer in the list.

### Saving and recovery

Save prompts wait for a successful save before continuing. Cancelling Save As
or encountering a write error keeps the document open. When closing the app,
**Save All** includes every unsaved batch file, including unchecked files.
Tracks extracted for editing start as unsaved documents, so saving asks for a
permanent output location.

Recovery copies are separate from the original subtitle files. Changes are
saved to recovery after a short idle delay, with a periodic check every ten
seconds. On the next launch, choose **Restore** to bring unsaved documents back
into the editor/batch view, **Discard Recovery Copies** to remove them, or
**Later** to keep them for another launch. Current work continues to receive
its own recovery copies when an older session is deferred. Recovery restores
document content; undo history starts fresh. Use Save or Save As to write the
restored work to a subtitle file.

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

### Running the tests

The test suite uses `pytest` and covers the parsers, models, command stack,
converters, widgets, and the main window (over 1000 tests).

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
├── screenshots/          # screenshots used in this README
├── gsub/      # application source
│   ├── commands/         # undo/redo command pattern
│   ├── converters/       # format conversion
│   ├── extractors/       # subtitle extraction from video
│   ├── models/           # data models (TimeCode, SubtitleEntry, …)
│   ├── parsers/          # SRT / ASS parsers + encoding detection
│   └── widgets/          # GTK widget glue
├── tests/                # pytest suite
├── setup.py              # pip/setuptools build
└── meson.build           # system (meson) build
```

## License

Gsub is free software, released under the **GNU General Public License v3.0 or
later**. See the [`LICENSE`](LICENSE) file for the full text.
