"""Opt-in GTK workflow benchmark. Run with Python under Xvfb, outside pytest.

Build the selected source tree's GResource first. Native editor input uses
the X11 and XTest shared libraries. Fixtures, saves and settings are temporary.
"""

import argparse
import cProfile
import ctypes
import json
import os
from pathlib import Path
import platform
import pstats
import resource
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep


QUERY = "checkpoint"
REPLACEMENT = "station"
BATCH_OFFSET = -750
HEARTBEAT_MS = 5
ASS_HEADER = """[Script Info]
Title: Gsub benchmark
ScriptType: v4.00+
PlayResX: 1280
PlayResY: 720

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,DejaVu Sans,26,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,2,10,10,10,1
Style: Sign,DejaVu Sans,34,&H0000FFFF,&H000000FF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,1,0,8,24,24,24,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def timestamp(ms, extension):
    hours, remainder = divmod(ms, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, millis = divmod(remainder, 1000)
    if extension == "srt":
        return f"{hours:02}:{minutes:02}:{seconds:02},{millis:03}"
    return f"{hours}:{minutes:02}:{seconds:02}.{millis // 10:02}"


def cue(position, file_number, extension):
    start = position * 3250 + 220
    text = f"The {QUERY} is ahead ({file_number:02}/{position + 1:05})."
    if position % 10 == 0:
        text += " Follow the blue lights toward the marked exit."
    if position % 4 == 0:
        if extension == "srt":
            text = f"<i>{text}</i>"
        else:
            text = r"{\i1}" + text
    return start, start + 3000, text


def write_fixture(path, count, number=0):
    extension = path.suffix[1:]
    lines = [] if extension == "srt" else [ASS_HEADER]
    for position in range(count):
        start, end, text = cue(position, number, extension)
        start, end = timestamp(start, extension), timestamp(end, extension)
        if extension == "srt":
            lines.append(f"{position + 1}\n{start} --> {end}\n{text}\n\n")
        else:
            layer = position % 2
            style = "Sign" if layer else "Default"
            lines.append(f"Dialogue: {layer},{start},{end},{style},Speaker,0,0,0,,{text}\n")
    path.write_text("".join(lines), encoding="utf-8")


class Workflow:
    def __init__(self, directory, source, profile):
        os.environ["XDG_CONFIG_HOME"] = str(directory / "config")
        os.environ["GSETTINGS_BACKEND"] = "memory"
        sys.path.insert(0, str(source))
        from gsub import logger

        # Isolate application logs as well as GLib configuration and recovery.
        setup_logger = logger.setup_logger
        logger.setup_logger = lambda name: setup_logger(name, directory / "logs")
        from gsub.main import GsubApplication
        from gi.repository import Adw, Gio, GLib, Gtk
        import gsub

        assert Path(gsub.__file__).resolve().is_relative_to(source)
        self.adw, self.gio, self.glib, self.gtk = Adw, Gio, GLib, Gtk
        self.directory = directory
        self.context = GLib.MainContext.default()
        self.profile = profile
        self.app = GsubApplication()
        self.app.set_flags(Gio.ApplicationFlags.NON_UNIQUE)
        self.app.register(None)
        self.app.activate()
        self.window = self.app.window
        self.last_heartbeat = monotonic()
        self.longest_gap = 0
        self.heartbeat = GLib.timeout_add(HEARTBEAT_MS, self._record_gap)
        self.frame()

    def _record_gap(self):
        now = monotonic()
        self.longest_gap = max(self.longest_gap, now - self.last_heartbeat)
        self.last_heartbeat = now
        return self.glib.SOURCE_CONTINUE

    def wait(self, predicate):
        deadline = monotonic() + 120
        while not predicate():
            if monotonic() > deadline:
                raise TimeoutError("GTK condition did not complete")
            if not self.context.iteration(False):
                sleep(0.001)

    def frame(self):
        """Wait for a GTK frame including layout and paint."""
        painted = False
        clock = self.window.get_frame_clock()

        def finish(_clock):
            nonlocal painted
            painted = True

        handler = clock.connect("after-paint", finish)
        self.window.queue_draw()
        try:
            self.wait(lambda: painted)
        finally:
            clock.disconnect(handler)

    def measure(self, name, operation, *, paint=True):
        if self.profile == name:
            profiler = cProfile.Profile()
            profiler.enable()
        self.longest_gap = 0
        self.last_heartbeat = start = monotonic()
        result = operation()
        if paint:
            self.frame()
        finish = monotonic()
        # Also count a block which ends before the scheduled heartbeat runs.
        self.longest_gap = max(self.longest_gap, finish - self.last_heartbeat)
        if self.profile == name:
            profiler.disable()
            pstats.Stats(profiler).strip_dirs().sort_stats("cumulative").print_stats(35)
        return result, {
            "ms": round((finish - start) * 1000, 1),
            "max_gap_ms": round(self.longest_gap * 1000, 1),
        }

    def file(self, path):
        return self.gio.File.new_for_path(str(path))

    def action(self, name):
        action = self.window.lookup_action(name)
        assert action is not None and action.get_enabled(), name
        action.activate(None)

    def editor(self, extension, count):
        path = self.directory / f"editor-{count}.{extension}"
        write_fixture(path, count)
        window = self.window
        view = window.editor_panel.text_view
        buffer = view.get_buffer()
        timings = {}

        def open_and_type():
            assert window.open_file(self.file(path))
            assert len(window.document.entries) == count
            window.subtitle_list.select_entry(0)
            assert view.grab_focus()
            self.frame()
            before = buffer.get_char_count()
            send_x11_key(window)
            self.wait(lambda: buffer.get_char_count() == before + 1)

        _, timings["open_to_input"] = self.measure("open_to_input", open_and_type, paint=False)
        window.editor_panel.flush_pending_changes()
        self.action("undo")
        assert window.document.entries[0].text == cue(0, 0, extension)[2]
        self.action("save")
        self.frame()

        _, timings["find_replace_open"] = self.measure("find_replace_open", lambda: self.action("replace"))
        dialog = window._replace_dialog
        dialog.replace_entry.set_text(REPLACEMENT)
        _, timings["find_preview"] = self.measure("find_preview", lambda: dialog.search_entry.set_text(QUERY))
        assert len(dialog.matches) == count
        _, timings["replace_all"] = self.measure("replace_all", lambda: dialog.replace_all_button.emit("clicked"))
        assert not dialog.matches
        assert all(entry.text == cue(position, 0, extension)[2].replace(QUERY, REPLACEMENT)
                   for position, entry in enumerate(window.document.entries))
        dialog.close()
        self.wait(lambda: window._replace_dialog is None)
        self.action("undo")
        # Leave no queued dirty recovery write competing with the review.
        self.action("save")
        self.frame()

        _, timings["quality_check"] = self.measure("quality_check", lambda: self.action("quality-check"))
        issues = window._quality_dialog.issues
        assert {issue.position for issue in issues if issue.code == "text.line_length"} == set(range(0, count, 10))
        return {"format": extension, "cues": count, "quality_issues": len(issues), "timings": timings}

    def batch(self, cues_per_file):
        window = self.window
        paths = {"srt": [], "ass": []}
        mixed = []
        for number in range(50):
            extension = "ass" if number % 2 else "srt"
            path = self.directory / f"batch-{number:02}.{extension}"
            write_fixture(path, cues_per_file, number)
            paths[extension].append(path)
            mixed.append(path)

        self.action("batch")
        self.frame()
        added, mixed_timing = self.measure("mixed_load", lambda: window._add_batch_files(
            [self.file(path) for path in mixed]))
        if added == len(mixed):
            results = [self._batch_shift("mixed", mixed, cues_per_file)]
        else:
            assert added == 25
            assert {item.format_name for item in window.batch_file_list.get_all_files()} == {"SRT"}
            results = [self._batch_shift("srt", paths["srt"], cues_per_file)]
            window.batch_file_list.clear()
            added_ass, ass_load = self.measure("ass_load", lambda: window._add_batch_files(
                [self.file(path) for path in paths["ass"]]))
            assert added_ass == 25
            results.append(self._batch_shift("ass", paths["ass"], cues_per_file))
            results[-1]["timings"]["load"] = ass_load
        return {"cues_per_file": cues_per_file, "mixed_requested": 50, "mixed_added": added,
                "mixed_load": mixed_timing, "batches": results}

    def _batch_shift(self, extension, paths, count):
        from gsub.widgets.batch_confirm_dialog import BatchConfirmDialog

        window = self.window
        timings = {}
        window.batch_operations.offset_row.set_value(BATCH_OFFSET)
        assert window.batch_apply_btn.get_sensitive()
        window.batch_apply_btn.emit("clicked")
        dialog = None

        def find_confirmation():
            nonlocal dialog
            toplevels = self.gtk.Window.list_toplevels()
            dialog = next((widget for toplevel in toplevels for widget in descendants(toplevel)
                           if isinstance(widget, BatchConfirmDialog)), None)
            return dialog is not None

        self.wait(find_confirmation)
        self.frame()

        def confirm():
            dialog.on_apply(None)
            self.wait(lambda: window.batch_command_manager.can_undo())

        _, timings["shift"] = self.measure(f"{extension}_shift", confirm)
        self._check_batch(count, BATCH_OFFSET, dirty=True)
        _, timings["undo"] = self.measure(f"{extension}_undo", lambda: self.action("undo"))
        self._check_batch(count, 0, dirty=False)
        _, timings["redo"] = self.measure(f"{extension}_redo", lambda: self.action("redo"))
        self._check_batch(count, BATCH_OFFSET, dirty=True)
        _, timings["save"] = self.measure(f"{extension}_save", lambda: window.batch_save_btn.emit("clicked"))
        self._check_batch(count, BATCH_OFFSET, dirty=False)
        window.batch_file_list.clear()
        added, timings["reopen"] = self.measure(f"{extension}_reopen", lambda: window._add_batch_files(
            [self.file(path) for path in paths]))
        assert added == len(paths)
        self._check_batch(count, BATCH_OFFSET, dirty=False)
        return {"format": extension, "verified_files": added, "timings": timings}

    def _check_batch(self, count, offset, *, dirty):
        from gsub.models import ASSStyle

        styles = [
            ASSStyle(name="Default", fontname="DejaVu Sans", fontsize=26, secondary_color="&H000000FF"),
            ASSStyle(name="Sign", fontname="DejaVu Sans", fontsize=34, primary_color="&H0000FFFF",
                     secondary_color="&H000000FF", bold=True, outline=1, alignment=8,
                     margin_l=24, margin_r=24, margin_v=24),
        ]
        for item in self.window.batch_file_list.get_all_files():
            path = Path(item.file_path)
            extension = path.suffix[1:]
            number = int(path.stem.removeprefix("batch-"))
            document = item.document
            assert len(document.entries) == count
            assert item.modified == document.modified == dirty
            if extension == "ass":
                assert document.styles == styles
                assert document.metadata["PlayResX"] == "1280" and document.metadata["PlayResY"] == "720"
            for position, entry in enumerate(document.entries):
                start, end, text = cue(position, number, extension)
                assert entry.start_time.total_milliseconds == max(0, start + offset)
                assert entry.end_time.total_milliseconds == max(0, end + offset)
                assert entry.text == text
                if extension == "ass":
                    assert entry.style == ("Sign" if position % 2 else "Default")
                    assert entry.layer == position % 2 and entry.actor == "Speaker"

    def close(self):
        self.glib.source_remove(self.heartbeat)
        self.window._stop_recovery_timer()
        self.window.destroy()


def descendants(widget):
    yield widget
    child = widget.get_first_child()
    while child is not None:
        yield from descendants(child)
        child = child.get_next_sibling()


def send_x11_key(window):
    """Exercise the mapped editor with one native X11 key under Xvfb."""
    import gi
    gi.require_version("GdkX11", "4.0")
    from gi.repository import GdkX11

    x11 = ctypes.CDLL("libX11.so.6")
    xtest = ctypes.CDLL("libXtst.so.6")
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XSetInputFocus.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    x11.XKeysymToKeycode.restype = ctypes.c_ubyte
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    xtest.XTestFakeKeyEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]

    surface = window.get_surface()
    assert isinstance(surface, GdkX11.X11Surface), "Run under Xvfb with GDK_BACKEND=x11"
    display = x11.XOpenDisplay(None)
    assert display
    try:
        x11.XSetInputFocus(display, surface.get_xid(), 2, 0)
        key = x11.XKeysymToKeycode(display, ord("x"))
        assert key and xtest.XTestFakeKeyEvent(display, key, True, 0)
        assert xtest.XTestFakeKeyEvent(display, key, False, 0)
    finally:
        x11.XCloseDisplay(display)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=("editor", "batch"))
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--format", choices=("srt", "ass"), default="srt")
    parser.add_argument("--cues", type=int, default=1000, help="Cues per file")
    parser.add_argument("--profile", help="Print a cProfile report for the named phase, such as quality_check")
    args = parser.parse_args()
    if args.cues < 1:
        parser.error("--cues must be positive")
    with TemporaryDirectory(prefix="gsub-benchmark-") as temp:
        workflow = Workflow(Path(temp), args.source.resolve(), args.profile)
        try:
            if args.case == "editor":
                result = workflow.editor(args.format, args.cues)
            else:
                result = workflow.batch(args.cues)
            result.update(
                peak_rss_mib=round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1),
                gtk=f"{workflow.gtk.get_major_version()}.{workflow.gtk.get_minor_version()}.{workflow.gtk.get_micro_version()}",
                libadwaita=f"{workflow.adw.get_major_version()}.{workflow.adw.get_minor_version()}.{workflow.adw.get_micro_version()}",
                python=platform.python_version(),
                heartbeat_ms=HEARTBEAT_MS,
            )
            print(json.dumps(result, sort_keys=True), flush=True)
        finally:
            workflow.close()


if __name__ == "__main__":
    main()
