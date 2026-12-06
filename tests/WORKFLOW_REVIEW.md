# Gsub Editor workflow review

Baseline revision `2916c7777d4742aaf2e8cc94be8d808b53c3d25e`. Revised measurements use the working tree and rebuilt Blueprint resources.

## Editor menu

Each row represents one menu section. **Convert Format** retains its SRT and ASS submenu.

| Before | After |
| --- | --- |
| Undo · Redo | New Subtitle · Open Subtitle… · Save As… · Convert Format |
| New · Open… · Save As… · Convert Format | Open Video… |
| Batch Operations… | Find and Replace… · Quality Check… |
| Open Video… · Go to Timestamp… · Toggle Video Player · Select Audio/Subtitle Tracks… · Set Subtitle Start Here · Set Subtitle End Here · Play Selected Cue · Loop Selected Cue / Stop Loop | Batch |
| Find… · Find and Replace… · Split Subtitle at Cursor · Merge Selected Subtitles · Rebalance Text · Subtitle Quality Check… · Time Shift… · ASS/SSA Info… · ASS/SSA Styles… · Batch Edit Styles… · Sort by Time | Keyboard Shortcuts · About Gsub |
| Keyboard Shortcuts · About Gsub | |

- The main menu went from 28 to 10 top-level items. Open and Save stay in the header alongside Undo, Redo, the video toggle, and the Quality Check button. The labeled Quality Check and Batch menu entries also give keyboard users a route through the main menu.
- The subtitle list has a Find button and a Subtitle Tools menu for split, merge, rebalance, shift, and sort. Right-click, Menu, or Shift+F10 opens the cue menu, which includes **Bulk Apply Style…** for ASS/SSA. Tab enters the list once, arrows move between cues, and Enter focuses the text editor. Closing Find returns focus to the selected cue.
- The header shows **Styles** for ASS/SSA documents, with **Edit Styles…**, **Edit Style Properties in Bulk…**, and **Script Info…**. This works before selecting a cue. The editor’s **Cue Style** field assigns an existing style to the selected cue.
- The player puts **Set Start** and **Set End** below the timeline. The current-time readout opens **Go to Timestamp**. Cue Playback contains play, loop, and playback settings. Video Options contains the track picker, volume, and subtitle size.
- Batch keeps **Apply…**, **Save Selected**, and **Save Selected As…** in view while its settings scroll. SRT batches show the timing controls. ASS/SSA batches also show resolution and style properties. The main menu's Batch entry gives keyboard users a route when the view switcher focuses the active tab.

## Pointer and keyboard walkthroughs

Native X11 input on a 1,190 × 830 GTK window, starting with a temporary subtitle file already open and focus on **Add Subtitle** for the keyboard paths. A key chord, click, scroll detent, or continuous typing burst counts as one interaction. Counts describe the paths actually taken. The timing task stops at the edit; the other tasks include saving unless noted.

| Task | Before | After |
| --- | --- | --- |
| **Correct SRT text with the pointer** | Main Menu → Find and Replace… → enter `ticket` and `pass` → Replace All → dialog close → header Save. **6 clicks + 2 entries.** The command was below the video section. | Same **6 clicks + 2 entries**. Find and Replace is near the top of the shorter menu, and the list has a direct Find button for locating a cue to edit individually. |
| **Correct SRT text by keyboard** | Ctrl+H → query → Tab → replacement → Tab ×13 → Enter. **18 to apply.** Escape left the dialog open in this run, so the audit used the title-bar close button before saving. | Ctrl+H → query → Tab → replacement → Tab ×6 → Enter → Escape → Ctrl+S. **11 to apply, 13 to save.** Replace actions come before preview rows in the Tab order. |
| **Edit an ASS style with the pointer** | Main Menu → ASS/SSA Styles… → Font Size + → Apply → Save. **5 clicks.** Styles shared a long section with text, timing, and script info commands. | Styles → Edit Styles… → Font Size + → Apply → Save. **5 clicks.** Default font size changed from 42 to 43 and was verified on disk. |
| **Edit an ASS style by keyboard** | Shift+Tab → Enter → Down ×13 → Enter to reach the dialog. **16 to open, 26 to save.** | Shift+Tab ×4 → Enter → Enter. **6 to open, 16 to save.** Both runs used Tab ×3 → Up → Shift+Tab ×4 → Enter → Ctrl+S in and after the dialog. |
| **Time a cue against video with the pointer** | Main Menu → Open Video… → choose file → Open → select cue → time readout → enter `1.2` → Go → repeat-icon popover → Set Start Here. **9 clicks + 1 entry.** The repeat icon was easy to read as looping only. | Same through Go, then direct **Set Start**. **8 clicks + 1 entry.** The cue start moved from 200 ms to the decoded frame at 1,200 ms. |
| **Time a cue against video by keyboard** | Ctrl+Shift+O → Down → Enter → Ctrl+F → `last train` → Escape → Ctrl+G → `1.2` → Enter → Ctrl+Alt+S. **10.** Tab reached the list scroller and skipped the cue rows. | Ctrl+Shift+O → Down → Enter → Tab ×3 → Enter on first cue → Ctrl+G → `1.2` → Enter → Ctrl+Alt+S. **11.** The cue can be selected without a known search term. Undo/redo restored 200 ms and 1,200 ms. |
| **Shift two files in Batch with the pointer** | Batch Operations tab → Add Files → select both → Open → +1s → Apply Operations → confirm → Save All. **9 clicks + 2 scroll detents + 3 toast dismissals** in the observed run. Apply started below the visible settings, then a toast covered it. | Batch tab → Add Files → select both → Open → +1s → Apply… → confirm → Save Selected. **9 clicks.** First cue starts changed to 1,200 ms and 1,100 ms on disk. |
| **Shift two files in Batch by keyboard** | Main Menu → Batch Operations… → Add Files → choose both → +1s → Tab ×12 to Apply Operations → confirm → Save All. **41.** The focus path included ASS controls in an SRT session. | Main Menu → Batch → Add Files → choose both → +1s → Tab ×2 to Apply… → confirm → Save Selected. **34.** Undo/redo was verified with Ctrl+Z and Ctrl+Shift+Z, two additional interactions in either build. |

At **730 × 670 content pixels**, checked SRT and ASS with video loaded and with the player hidden. The list and editor fit side by side, the two timing rows fit without horizontal clipping, and both player endpoint buttons remained visible. The loaded-video layout allocated 150 pixels to the timeline in this window. The ASS cue’s Default style and all three Batch footer buttons were legible at that width. Native input also verified double-click and Enter focus the text editor, spaces and periods stay in text, Delete edits a character, right-click selects the intended cue, and Shift+F10 reopens that cue’s menu. Cancelling New and Open with unsaved edits preserved the edit and allowed it to be saved.

## Performance

Fedora 45 x86_64, Intel Core i7-7700HQ, 15 GiB RAM, Python 3.15.2, GTK 4.24.2, libadwaita 1.10.0, Xvfb 1,280 × 1,024 × 24, and the Cairo renderer. Three trials per case and build, each in a fresh process, with coverage disabled. The generator produces the same 1,000 or 10,000 cues on both builds. Styled ASS includes two named styles, distinct layers, and inline overrides.

Values are **baseline → revised**. Workflow times are medians in milliseconds. GTK gaps and RSS are the largest observed across the three trials. The 5 ms GLib heartbeat measures the elapsed interval between dispatches. Open starts at the application’s file handler after selection and ends when the mapped editor accepts a native X11 key. The editor runs without video. Find/Replace and Quality Check end after the next GTK paint. The large files produced 2,000 quality issues each.

| Format and cues | Open to input | Find/Replace open | Match preview | Replace All | Quality Check | Longest GTK gap (ms) | Peak RSS (MiB) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| SRT 1,000 | 387.6 → 258.9 | 27.0 → 36.9 | 121.6 → 108.5 | 510.4 → 294.2 | 385.7 → 312.7 | 502.1 → 332.3 | 254.2 → 254.3 |
| SRT 10,000 | 1,101.3 → 1,200.7 | 27.8 → 37.4 | 521.4 → 474.4 | 2,334.7 → 1,421.1 | 4,734.2 → 3,334.9 | 4,784.8 → 2,586.0 | 350.1 → 346.9 |
| ASS 1,000 | 490.7 → 317.8 | 30.1 → 27.8 | 129.1 → 104.2 | 474.8 → 293.2 | 464.6 → 320.3 | 458.3 → 311.8 | 255.3 → 252.5 |
| ASS 10,000 | 1,422.0 → 969.1 | 30.6 → 24.3 | 451.3 → 367.3 | 2,386.1 → 1,443.4 | 4,712.0 → 3,564.8 | 4,222.3 → 2,557.4 | 356.5 → 352.9 |

The Batch run submitted **50 alternating SRT and styled ASS files** with 1,000 cues each. The app admitted the first 25 SRT files because a Batch session accepts one format. To exercise all 50 files, the harness shifted the admitted SRT files and then ran a second pass with the 25 ASS files. Both passes applied −750 ms, including clamping at zero, then undid, redid, saved, and reopened temporary copies. It checked the timings and text of all 50,000 cues, ASS text overrides, style assignments and full style definitions, layers, actors, script resolution, and dirty flags.

| 25-file pass | Load or mixed admission | Shift | Undo | Redo | Save | Reopen |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| SRT, submitted with ASS files | 1,736.4 → 709.5 | 2,497.0 → 1,516.6 | 716.4 → 571.4 | 1,155.1 → 824.4 | 105.1 → 72.5 | 1,499.2 → 470.9 |
| ASS | 1,987.4 → 666.2 | 3,036.7 → 1,557.7 | 825.2 → 613.1 | 1,154.2 → 918.9 | 99.4 → 80.0 | 1,837.1 → 681.0 |

Batch’s longest GTK gap was **3,179.2 → 1,669.0 ms**. Peak Batch RSS rose from **339.4 to 353.0 MiB**. Opening the 10,000-cue SRT took about 100 ms longer in the final series. These three-trial results describe this machine and renderer.

### Profiles and changes

- On the 10,000-cue ASS Quality Check, `cProfile` counted three quality scans and two issue renders on initial open. The revised panel scans and renders once. Large issue lists still spend seconds in GTK layout and paint.
- Replace All refreshed the search once through the window’s mutation callback and again in the dialog. The dialog now performs one post-command refresh. Building the command and refreshing the subtitle list still accounts for part of the wait.
- The 25-file admission profile counted 325 serializations because the saved-state lookup eagerly evaluated its fallback. Existing file baselines are now reused. The Batch shift profile attributed about 8.5 of 9 profiled seconds to `deepcopy`. The command retains its private prepared state and copies that state when restoring it to live documents.
- Open-file profiling found subtitle item construction and parsing accounted for much of the synchronous time. GTK rows now use a native list item child and avoid the baseline ActionRow parent warnings. The editor still builds all model items on open.

## Reproduce the measurements

Run from the revised repository root. This requires Gsub’s GTK dependencies, Xvfb, and the X11 and XTest shared libraries. The harness creates its subtitle files, saved copies, configuration, and logs in temporary directories. It runs only when invoked directly.

```bash
baseline=$(mktemp -d /tmp/gsub-baseline.XXXXXX)
results=$(mktemp -d /tmp/gsub-results.XXXXXX)
git archive 2916c7777d4742aaf2e8cc94be8d808b53c3d25e | tar -xf - -C "$baseline"
make -C "$baseline" build-resources
make build-resources

gtk_session() {
  env -u WAYLAND_DISPLAY -u COVERAGE_PROCESS_START -u PYTEST_ADDOPTS \
    GTK_A11Y=none GTK_IM_MODULE=simple GDK_BACKEND=x11 GSK_RENDERER=cairo \
    xvfb-run -a -s '-screen 0 1280x1024x24' "$@"
}

run_matrix() {
  gtk_session bash -e -c '
    for trial in 1 2 3; do
      for format in srt ass; do
        for cues in 1000 10000; do
          python3 tests/benchmark_gtk_workflows.py editor --source "$1" \
            --format "$format" --cues "$cues"
        done
      done
      python3 tests/benchmark_gtk_workflows.py batch --source "$1" --cues 1000
    done
  ' gsub-benchmark "$1"
}

run_matrix "$baseline" > "$results/baseline.jsonl" 2> "$results/baseline.stderr"
run_matrix "$PWD" > "$results/revised.jsonl" 2> "$results/revised.stderr"
```

Each JSON line records a trial, phase times, per-phase heartbeat gaps, and peak RSS. Take the median of each phase’s `ms` values, the maximum `max_gap_ms` across phases and trials, and the maximum `peak_rss_mib` across trials. Use the same `gtk_session` function for the baseline profiles, separate from timed runs.

```bash
for phase in open_to_input replace_all quality_check; do
  gtk_session python3 tests/benchmark_gtk_workflows.py editor --source "$baseline" \
    --format ass --cues 10000 --profile "$phase" \
    > "$results/$phase.profile" 2> "$results/$phase.stderr"
done
for phase in mixed_load ass_shift; do
  gtk_session python3 tests/benchmark_gtk_workflows.py batch --source "$baseline" \
    --cues 1000 --profile "$phase" \
    > "$results/$phase.profile" 2> "$results/$phase.stderr"
done
```

For the walkthroughs on an interactive desktop, use copies of the example files and generate a video. Run `python3 -m gsub.main` from either built tree with a corresponding scratch copy, then follow the table. The timing task uses the first cue and targets the frame at `1.2` seconds. Keep the two Batch files checked and use clean copies in each build.

```bash
fixtures=$(mktemp -d /tmp/gsub-walkthrough.XXXXXX)
cp examples/editing_tools_test.{srt,ass} examples/batch_undo_partner.{srt,ass} "$fixtures/"
ffmpeg -v error -f lavfi -i testsrc2=size=480x270:rate=25 \
  -f lavfi -i anullsrc=r=48000:cl=stereo -t 65 -c:v libx264 -pix_fmt yuv420p \
  -c:a aac "$fixtures/timing.mp4"
python3 -m gsub.main "$fixtures/editing_tools_test.srt"
```

## GTK test suite

**1,724 passed, 4 skipped**. The four skipped tests require a reference ASS file or test MKV absent from the checkout. The command below uses the same private display setup and temporary log/config directories as the test run.

```bash
make build-resources
GTK_IM_MODULE=simple GDK_BACKEND=x11 GSK_RENDERER=cairo GSETTINGS_BACKEND=memory \
  XDG_CONFIG_HOME=$(mktemp -d /tmp/gsub-test-config.XXXXXX) GTK_A11Y=none \
  xvfb-run -a -s '-screen 0 1280x1024x24' python3 -c '
from functools import partial
from tempfile import mkdtemp
import pytest
from gsub import logger
logger.setup_logger = partial(logger.setup_logger, log_dir=mkdtemp(prefix="gsub-test-logs-"))
raise SystemExit(pytest.main(["--no-cov", "-q", "-rs"]))
'
```

The native walkthrough and layout checks used X11 under Xvfb. Wayland input, screen-reader output, and a single 50-file mixed-format shift were outside the verified paths. The benchmark stderr still contains a libadwaita warning from the existing Batch file row widget.
