# Changelog

All notable changes to Gsub are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.0] - 2026-12-28

### Added
- **Subtitle translation workflow (`Ctrl+Alt+T`)**: added a persistent **Translation** panel beside the editor with support for **OpenAI-Compatible** endpoints (presets for OpenAI, Ollama, LM Studio, OpenRouter, DeepSeek, and Custom Endpoint), **Google Gemini**, **DeepL** (Free & Pro API with XML tag preservation and formality control), **LibreTranslate**, and **Google Translate (Free)**. Includes XML-safe markup protection (ASS `{...}` override blocks, `\N`/`\n`/`\h`, SRT HTML tags, and WebVTT `<v>`/`<c>`/`<lang>`/timestamp tags), multi-line checkbox selection and **Translate Selected…**, cue-status filters, live progress and cancellation, **Retry Failed**, custom instructions, `source = target` glossary, skip `Comment:` lines, RTL polish, a **Preferences → Translation** tab with **Test Connection**, secure API key storage via `libsecret` (with `0600` fallback `secrets.json` and env var overrides, never written to `config.json`), and `--share=network` in the Flatpak manifest.
- **Smart Original Reference card & translated export**: added a read-only per-cue **Original Reference** card in the editor panel for translated/edited/failed/skipped cues (or all matched cues when an external reference subtitle is loaded) with status pills, **Copy Original Text**, **Translate This Subtitle** (single-cue re-translate), **Revert to Original**, scrollable height clamping on long cues, and an inline **×** hide button (recoverable anytime via the Translation panel toggle, Editor menu, or `Ctrl+Alt+R`), alongside **Load Reference Subtitle…**, **Clear Reference**, and **Export Translated Copy…**.
- **Batch subtitle translation**: added **Translate Subtitles…** in Batch Operations (`BatchTranslateDialog`) with live per-file progress, a missing-key **Configure…** shortcut, partial-failure **Retry Failed**, and multi-file atomic undo/redo (`BatchTranslateCommand`).
- **Automatic ASS RTL layout (`Encoding = -1`)**: automatically enables `Encoding = -1` on ASS styles (undoably) when editing mid-line tags on RTL cues, switching tagged RTL cues to another style, converting RTL SRT/VTT documents to ASS/SSA, initializing/adding new ASS/SSA styles, or translating into RTL target languages, with Compatibility validation for empty-styles RTL inline-tag documents.
- **Inline spell checking**: live misspelling underlines in the subtitle text editor via `libenchant-2` / Hunspell dictionaries (with markup-aware tokenization skipping ASS `{...}` blocks, `\N`/`\n`/`\h` escapes, SRT/VTT HTML tags, URLs, and emails), right-click replacement suggestions, persistent **Add to Dictionary** (`user_dictionary.txt`), session **Ignore**, and Preferences controls to toggle spell checking or choose a dictionary language (`Automatic` or any installed dictionary).
- **RTL / BiDi subtitle helpers**: formatting-aware **Fix RTL Punctuation**, **Wrap as RTL**, **Wrap as LTR**, and **Strip BiDi Controls** actions in the **Transform Text → RTL / BiDi** submenu (undoable via `TransformTextCommand`), plus per-paragraph **Auto / LTR / RTL** direction toggles and an **Insert RLM** (`U+200F`) button in the editor toolbar.
- **Preferences Appearance & Reset to Defaults**: added an **Appearance** color scheme selector (**Follow System**, **Light**, **Dark**) applied at startup and live, plus a confirmation-guarded **Reset to Defaults** action on the **General** tab.
- **Batch property auto-selection**: changing any of the 22 style properties (Text, Colours, Layout) or the target style list in Batch Operations now ticks its checkbox automatically, including while typing into spin rows; unticking manually still works.
- **Editable batch resolution**: Width/Height are always editable and enable **Change Resolution** automatically when edited.
- **Live typing in batch Time Shift**: typing an offset immediately enables **Apply…**; pending typed values are committed before applying.
- Shortcut hints in tooltips for skip back/forward (`Shift+Left`/`Shift+Right`), Add Files (`Ctrl+Shift+A`), and Remove file (`Delete`), plus a `Delete` hint on the subtitle list **Remove** menu item.

### Changed
- **Preferences dialog tabs**: organized Preferences into 5 concise tabs (**General**, **Editor**, **Playback**, **Quality**, and **Translation**) and widened default content width (`760 px`) so all tabs fit cleanly without ellipsizing.
- **Runtime & deprecation cleanup**: migrated `Adw.MessageDialog` to `Adw.AlertDialog`, `Adw.AboutWindow` to `Adw.AboutDialog`, `Gtk.CssProvider.load_from_data` to `load_from_string`, and replaced `Adw.ActionRow` inside batch `Gtk.ListView` rows with a styled `Gtk.Box` to eliminate `Adwaita-WARNING` output.
- Redrew the Batch icon (`gsub-documents-symbolic`) in native GNOME/Adwaita symbolic style to match the other header icons.
- Space, Left/Right, `,`/`.`, and subtitle size keys are handled in the capture phase when a video is loaded, so they work no matter which control has focus (text inputs, sliders, open menus, and dialogs are respected).
- Menu buttons no longer grab focus on click, so pressing Space after using a menu no longer reopens it (Tab navigation is unchanged).
- Accelerators canonicalized to `<Primary>`; `Ctrl+J` renamed to **Jump to Selected Subtitle** to match its behavior.
- Shortcuts dialog shows timeline mouse gestures as readable text instead of raw keysyms or "No Shortcut" placeholders.
- Refreshed README and AppStream screenshots (Home, Editor with video and waveform, visual tag editing, Quality Check, Batch Operations).

### Fixed
- Missing icon shown next to modified files in the batch file list after applying a change.
- Editor main menu becoming very wide after opening files with long names (recent file labels are now middle-truncated, Unicode/CJK aware).
- Left/Right seek keys swallowed by the subtitle list; subtitle size keys (`+`/`=`/`-`/`0`) unreachable after clicking the video or timeline, and wrongly triggered with `Ctrl`/`Alt`.
- Window shortcuts (`Delete`, undo/redo, etc.) firing on the main window behind an open dialog.
- `Alt+Delete` removing batch files; `Delete`/`Ctrl+Shift+Delete` now work anywhere in the Batch view and support the keypad.
- Stale `Ctrl+N` hint in `examples/sample.srt`.

## [0.9] - 2026-12-06

### Added
- **WebVTT (`.vtt`) support** across models, `VTTParser`, `FormatConverter` (`VTT ↔ SRT`, `VTT ↔ ASS/SSA`), container extractors, `text/vtt` desktop MIME registration, recovery snapshots, and live libmpv preview.
- **Explicit encoding override**: added **Reopen with Encoding…** and **Export with Encoding…** actions and encoding picker dialog (`Auto-detect`, `UTF-8`, `UTF-8 with BOM`, `UTF-16 LE/BE`, `Windows-1252`, `Windows-1256`, `Windows-1251`, `ISO-8859-1`, `ISO-8859-6`, `Shift-JIS`, `GBK`, `EUC-KR`).
- **Unified Preferences dialog** (`Ctrl+,`, `Adw.PreferencesDialog`) with **General**, **Editor & ASS**, **Video & Timeline**, and **Quality** pages backed by `gsub/preferences.py`.
- **Home screen & multi-file launch enhancements**: Recent Files list with **Clear Recent** (and a **Recent Files** submenu in the Editor), **Home Screen** back-navigation (`Ctrl+Shift+H` and header button) that preserves open work, Home screen drag-and-drop, and multi-file `Exec=gsub %F` launch (video + subtitle pairing or multiple subtitles routed to Batch mode).
- **ASS cue metadata editing**: `EditEntryMetadataCommand` and a **Metadata (ASS)** section in the editor panel for `Layer`, `Actor / Speaker`, and `Effect`, plus layer and actor indicators in the subtitle list.
- **Expanded visual ASS override-tag editor**: added structured and menu controls for `\an` (3×3 alignment grid), `\alpha` / `\1a`–`\4a` (alpha), `\2c` (secondary colour), `\fscx`/`\fscy` (scale), `\frz`/`\frx`/`\fry` (rotation), `\fad(in,out)` / `\fade`, `\move(x1,y1,x2,y2)` (with spin controls), `\org`, `\clip`/`\iclip`, `\r` (reset style), and **Custom Tag…**, plus **Wrap selection** mode in the inline Add Formatting dialog and non-mutating visual anchors for mid-line tag blocks.
- **SRT/VTT formatting toolbar & live quality highlights**: added compact **Bold (`<b>`)**, **Italic (`<i>`)**, **Underline (`<u>`)**, and **Color (`<font>`)** buttons in the editor panel, plus live warning/error highlighting on the **Readability** row against `QualitySettings`.
- **Video player controls & MKV font attachments**: added visible **Previous frame** / **Next frame** buttons, **Mute / Unmute** toggle (with persisted volume/mute state), **Toggle subtitle visibility** button, click-to-play/pause on the video canvas, a clickable playback speed pill, an FPS / resolution / frame readout, MKV font attachment extraction (`gsub/extractors/mkv_fonts.py`) passed to libmpv via `sub_fonts_dir`, and waveform loading progress, `ffmpeg` fallback, auto-normalized gain, and error state feedback.
- **Timeline productivity features**: added visible zoom-out/reset/zoom-in buttons and horizontal scrollbar, playhead auto-follow (`ensure_visible`), edge and playhead snapping (`Shift` to bypass), cue index/text labels on wide regions, multi-selected region highlighting and `Ctrl + Drag` group moves, **Create Subtitle at Playhead** (`Ctrl+Alt+N`), and `Shift + Drag` cue creation on the timeline.
- **Compatibility panel navigation & Fix All**: added click-to-jump navigation (`CompatIssue.entry_index`) on entry-level issues, a **Fix All** button applying all auto-fixable issues in one undo step, and SRT/VTT compatibility validation (`srt.stray_ass_tags`, `timing.inverted`, `srt.unbalanced_tags`), plus new ASS checks (`style.undefined`, `timing.inverted`, `metadata.playres_missing`, inline `\c`/`\1c`–`\4c` validation, `\move` start-point bounds, and recursive `\t(...)` checks).
- **Quality quick-fixes & regex/field Find and Replace**: extended `QualityReview` and `QualityPanel` with previewable undoable fixes for all 9 check codes (`timing.overlap`, `timing.small_gap`, `timing.too_short`, `timing.too_long`, `timing.invalid_duration`, `text.reading_speed`, `text.empty`, `text.line_length`, `text.line_count`); added **Regex** mode (with capture-group backreferences), **Search in** field selector (`Visible Text`, `Raw Text / Tags`, `Style`, `Actor`, `Effect`), live selection tracking, and in-editor match span highlighting.
- **Batch operation parity**: added **All** / **None** selection buttons, empty-state **Add Files…** button, toolbar remove button, **Open in Editor** context action, **Batch Format Conversion**, **Batch Style Assignment**, and **Batch Find and Replace** (`CompositeCommand` batch undo), plus combined ASS/SSA batch loading.
- **Timing & text utilities**: added **Change Framerate / Stretch Time…** (`ScaleTimingCommand`), **Resolve Overlaps**, **Enforce Minimum Gap**, **Snap End to Next Start** (`BatchTimingFixCommand`), start-only / end-only target selection in **Time Shift**, **Transform Text** submenu (`UPPERCASE`, `lowercase`, `Title Case`, `Sentence case`, **Strip Formatting Tags**, **Strip SDH Annotations**), configurable `max_lines` in `rebalance_text`, **New Format** creation (**New SRT/ASS/SSA/WebVTT Subtitle**), multi-cue editing in the editor panel, and multi-row **Move Up** / **Move Down**.
- **Internationalization (`i18n`) workflow**: added `po/POTFILES.in`, `po/LINGUAS`, `po/meson.build`, `po/gsub.pot`, `make pot`, Meson `i18n.gettext('gsub', preset: 'glib')`, Meson prefix locale discovery, and `_()` wrapping across `gsub/window.py`.
- **Style dialog enhancements**: added **Duplicate Style** button and inline error banner in `ASSStylesDialog`, and added `PlayResX` / `PlayResY` to `COMMON_KEYS` in `ASSInfoDialog`.

### Changed
- **ASS/SSA 10 ms precision**: quantized timeline region drags/creations and `EditorPanel` millisecond spinbox steps/snaps to 10 ms centiseconds for ASS/SSA documents.
- **Text undo coalescing**: consecutive `EditTextCommand` edits on the same cue within the configured merge window coalesce into a single undo step via `CommandManager.execute_coalesced`.
- **Unified SRT/VTT tag handling & Quick Find parity**: standardized `SRT_CONTAINER_TAGS` and `<br>` → `\n` handling across `text_operations.py`, `search.py`, `quality.py`, and `window.py`; updated Quick Find (`Ctrl+F`) to use format-aware visible text, `.casefold()`, and match-centered snippets past 120 characters.
- **View-scoped action isolation**: disabled editor-only `win.*` actions in Home and Batch views and routed `win.open`/`win.save`/`win.save-as`/`win.replace` appropriately in Batch view.
- **Timeline smooth-scroll**: scaled wheel/touchpad scroll seek deltas proportionally to scroll delta magnitude.
- **Waveform caches**: bounded `_MEMORY_CACHE` and `~/.cache/gsub/waveforms/` disk cache with LRU eviction.
- **Compatibility button sensitivity**: kept the Compatibility button sensitive whenever a document is open (even with 0 issues) so users can inspect clean reports.
- **Cleanup**: removed unused `gsub/widgets/quality_dialog.py` and dead duplicate helpers in `gsub/parsers/ass_validator.py`.

### Fixed
- **Non-Western encoding auto-detection (`P0.1`)**: checked UTF-32-LE/BE BOMs before UTF-16 BOMs and ran `charset-normalizer` before `cp1252` fallback so Arabic (`Windows-1256`), Cyrillic (`Windows-1251`), Shift-JIS, GBK, and UTF-32-LE files no longer decode as mojibake.
- **ASS round-trip data loss (`P0.2`)**: preserved `Comment:` lines in `[Events]` (with a `Comment` indicator in the list), `[Fonts]`, `[Graphics]`, `[Aegisub Extradata]`, and unknown sections; stopped duplicating `; Script generated by Gsub` on every save; raised `ASSStyle.fontsize` upper limit from `200` to `10000`; and sanitized commas/newlines in serialized ASS style, actor, and effect fields.
- **Complete SSA v4 parsing & serialization (`P0.3`)**: emitted `[V4 Styles]`, 18-column SSA headers, `TertiaryColour`, `AlphaLevel`, `Marked=0`, and SSA↔ASS alignment (`10`/`11` ↔ `5`/`6`) mappings, and scanned `ScriptType:` throughout `[Script Info]` rather than only the first 10 lines.
- **Command integrity (`P0.4`)**: preserved `margin_l`/`margin_r`/`margin_v`, `layer`, `actor`, `effect`, and `is_comment` in `DuplicateEntryCommand`, and fixed `EditStyleCommand.undo()` to restore `style=None` accurately.
- **Format converter fidelity (`P0.5`)**: stripped `{\p1}...{\p0}` vector drawings and converted `\h` to non-breaking spaces in ASS→SRT; converted SRT HTML tags (`<i>`, `<b>`, `<u>`, `<s>`, `<strike>`, `<font>`, `<br>`) and entities to ASS tags with `style='Default'` in SRT→ASS/SSA; and preserved `ScriptType`, metadata, comments, extra sections, and cue fields in ASS↔SSA.
- **Subtitle extractor reliability (`P0.6`)**: fixed `TypeError` on `None` packet duration in `pyav_extractor`, fixed `59.996` centisecond minute/second carry in `_fmt_ass_time`, fixed 9-field `Comment:` ASS reconstruction, decoded MP4 `mov_text` (`tx3g`) 2-byte length prefixes and modifier atoms, transcoded `mov_text` with `-c:s srt` in `ffmpeg_fallback`, filtered bitmap codecs (`hdmv_pgs_subtitle`, `dvd_subtitle`, `dvb_subtitle`, `xsub`), and removed the silent single-track fallback that extracted wrong tracks.
- **Batch `Save Selected As…` & row binding (`P0.7`)**: kept `BatchFileRow` title/subtitle/format/count/modified state synced on path changes, fixed spurious `selection-changed` signals during GTK row recycling, added dirty-editor conflict checks and disk-overwrite confirmation prompts, and updated batch buttons/recovery state after Save As.
- **Video & track selection bugs (`P1.5`)**: surfaced mpv `end-file` and `loadfile` errors via `media-error` and an inline banner, fixed 1-based track index off-by-one labels, synced initial active audio track state, and added a **None / Mute** audio option.
- **ASS tag editor & parser bugs (`P1.4`)**: fixed case-insensitive tag lookup (`\FN`, `\R`, `\AN`) and recursive `\t(...)` parsing in `ass_tags.py`, and added inline error styling on invalid raw tag inputs.
- **Validator & font coverage accuracy (`P1.7`)**: fixed `tags.contradictory_bold` false positives on `{\b1}word{\b0}`, scoped `clamp_blur`/`strip_fsp` to `{...}` blocks only, stripped `{...}` and escapes before counting `sample_limit` in `font_coverage.py`, respected bold/italic and inline `\fn` overrides, and handled `style=None` cues.
- **Batch UI & history edge cases (`P1.9`, `P2.5`)**: added duplicate-path prevention, fixed `"Save Selected"` sensitivity, computed shared styles from checked files, called `BatchOperationsPanel.reset()`, fixed `TimeShiftCommand(positions=[])` semantics, prevented invalid action states for `insert-above`/`below`/`move-up`/`down`/`time-shift`/`sort-by-time`, pruned batch undo history selectively on file removal, showed per-file timing clamp details in `BatchConfirmDialog`, flagged disk collisions in `BatchRenameDialog`, raised `scale_x`/`scale_y` upper limit to `10000`, and updated ASS style preview alignment/scale rendering.

## [0.8] - 2026-11-12

### Added
- Save/Discard/Cancel protection, atomic saves, and crash recovery of unsaved editor and batch documents.
- Persistent Subtitle Quality Check panel with filters, ignored warnings, and previewed undoable text rebalance fixes.
- Playhead timing shortcuts (`Ctrl+Alt+S`, `Ctrl+Alt+E`), cue playback (`Ctrl+Alt+P`), and looping (`Ctrl+Alt+L`) with adjustable playback speed and pre/post-roll context.
- Go to Timestamp (`Ctrl+G` or current-time readout) with validated input.
- Formatting-aware Find and Replace (`Ctrl+H`), split (`Ctrl+Shift+K`), merge (`Ctrl+M`), rebalance (`Ctrl+Shift+B`), and multi-file atomic batch undo.

### Fixed
- Reliable seek feedback, rapid nudges, paused frame navigation, and stale-callback protection.

## [0.7] - 2026-08-23

### Added
- Visual editing for override tags anywhere in a line, with per-line groups and a right-click tag editor.
- Automatic compatibility issue refresh after every document change.
- Editable preview text in any language or length in the Styles dialog.
- Batch mode file removal via context menu or `Delete`, and sequential numbering in Batch Rename.
- Single-file Flatpak bundles attached to releases and CI running tests and lint.

### Fixed
- Escaped `&H…` color text in compatibility issues, case-insensitive font matching, and decimal `PlayRes` parsing.

## [0.6] - 2026-08-22

### Changed
- Changed Application ID to `io.github.obaidaalbitar.gsub` and overhauled packaging (`pyproject.toml`, sdists, Meson launcher).
- Configured `ruff` lint checks and fixed About dialog version reporting.
- Earlier in the cycle: waveform timeline with background peak decoding, visual ASS override-tag editor, semantic style inputs, batch operations, subtitle-track extraction, and compatibility panel with one-click fixes.
