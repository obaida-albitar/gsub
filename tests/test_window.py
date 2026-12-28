"""GTK integration tests for the real GsubWindow.

Instantiates one GsubWindow per module (it is heavy: template, subtitle
list, editor panel and a real mpv handle) against a registered (but never
run) Adw.Application. The video player attribute is replaced with a stub
after construction so no video is ever loaded into mpv; all other widgets
(subtitle list, editor panel, compatibility panel, batch panels) are real.

Handlers and actions are invoked directly — no file dialogs are driven.
Requires a display; skipped automatically when none is available.
"""

import shutil
import tempfile

import pytest

from gsub.resources import register_resources

try:
    from gi.repository import Adw, Gdk, Gio, GLib, Gtk
    register_resources()
    try:
        Gtk.init()
        Adw.init()
    except Exception:
        pass
    _HAS_DISPLAY = Gdk.Display.get_default() is not None
except Exception:  # pragma: no cover - environment without GTK
    _HAS_DISPLAY = False

pytestmark = pytest.mark.skipif(
    not _HAS_DISPLAY, reason="no display available for GTK widget tests"
)

try:
    from gsub.window import (
        GsubWindow, _window_key_lookup, _window_key_table,
    )
except Exception as exc:  # pragma: no cover - depends on GTK/libmpv stack
    pytest.skip(
        f"window module not importable in this environment: {exc}",
        allow_module_level=True,
    )

from gsub import window as window_module  # noqa: E402
from gsub.models import SubtitleFormat, TimeCode  # noqa: E402
from gsub.commands.subtitle_commands import EditTextCommand  # noqa: E402
from gsub.shortcuts import window_key_entries  # noqa: E402

SRT_CONTENT = """1
00:00:00,500 --> 00:00:02,000
First subtitle

2
00:00:02,500 --> 00:00:05,000
Second subtitle

3
00:00:05,500 --> 00:00:08,000
Third subtitle
"""

# Out-of-order SRT: the first block starts later than the second.
SRT_UNORDERED = """1
00:00:05,000 --> 00:00:06,000
Charlie

2
00:00:01,000 --> 00:00:02,000
Alpha

3
00:00:03,000 --> 00:00:04,000
Bravo
"""

# ASS with an invalid PrimaryColour (compat issue with a color fix) and a
# \blur(99) override in the dialogue (compat issue with a blur fix).
ASS_CONTENT = """[Script Info]
ScriptType: v4.00+

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,20,notacolor,&H000000FF,&H00000000,&H00000000,0,0,0,0,100.0,100.0,0.0,0.0,1,2.0,0.0,2,10,10,10,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,{\\blur(99)}Hello there
Dialogue: 0,0:00:03.00,0:00:04.00,Default,,0,0,0,,Second line
"""


class StubPlayer:
    """Video player stand-in recording every call the window makes."""

    def __init__(self):
        self.calls = []
        self.document = None
        self.current_audio_track = -1
        self.current_subtitle_track = -1
        self.position = 0.0
        self.audio_tracks = []
        self.subtitle_tracks = []
        self.embedded = (False, False)

    # Names must match the real VideoPlayerWidget API the window touches.
    def set_document(self, doc):
        self.calls.append(("set_document", doc))
        self.document = doc

    def load_video(self, path):
        self.calls.append(("load_video", path))

    def toggle_play_pause(self):
        self.calls.append(("toggle_play_pause",))

    def get_position(self):
        return self.position

    def seek(self, seconds):
        self.calls.append(("seek", seconds))
        self.position = seconds

    def frame_step(self, back=False):
        self.calls.append(("frame_step", back))

    def queue_subtitle_redraw(self):
        self.calls.append(("queue_subtitle_redraw",))

    def refresh_timeline_regions(self):
        self.calls.append(("refresh_timeline_regions",))

    def set_selected_position(self, position):
        self.calls.append(("set_selected_position", position))

    def set_selected_positions(self, positions):
        self.calls.append(("set_selected_positions", list(positions)))

    def set_timeline_preferences(self, snap_enabled=True, auto_follow=True):
        self.calls.append(("set_timeline_preferences", snap_enabled, auto_follow))

    def set_playback_settings(self, settings):
        self.calls.append(("set_playback_settings", settings))

    def get_available_tracks(self):
        return self.audio_tracks, self.subtitle_tracks

    def has_embedded_tracks(self):
        return self.embedded

    def set_audio_track(self, index):
        self.calls.append(("set_audio_track", index))

    def set_subtitle_track(self, index):
        self.calls.append(("set_subtitle_track", index))

    def subtitle_track_format(self, track_id):
        return "ass"

    def extract_subtitle_track(self, track_index, out_path, callback):
        self.calls.append(("extract_subtitle_track", track_index))

    def named(self, name):
        """Arguments of every call to *name* (unpacked when there is one)."""
        results = []
        for method, *args in self.calls:
            if method != name:
                continue
            results.append(args[0] if len(args) == 1 else tuple(args))
        return results


class RecordingTrackDialog:
    """Stands in for TrackSelectionDialog, recording construction.

    The window builds the real dialog via the module-level name, so tests
    monkeypatch gsub.window.TrackSelectionDialog with this class
    to observe that the dialog was created, presented, and with which
    track lists — without driving a real Adw.Dialog.
    """

    created = []

    def __init__(self, parent, audio_tracks, subtitle_tracks,
                 current_audio=-1, current_subtitle=-1):
        self.parent = parent
        self.audio_tracks = list(audio_tracks)
        self.subtitle_tracks = list(subtitle_tracks)
        self.connected = []
        self.presented = False
        self.presented_parent = None
        RecordingTrackDialog.created.append(self)

    @classmethod
    def reset(cls):
        cls.created = []

    def connect(self, signal, handler):
        self.connected.append(signal)

    def present(self, parent=None):
        self.presented = True
        self.presented_parent = parent


@pytest.fixture(scope="module")
def window():
    """One real GsubWindow with an isolated config dir and a stub player."""
    config_dir = tempfile.mkdtemp(prefix="gsub-window-tests-")
    original_config_dir = GsubWindow._get_config_dir
    GsubWindow._get_config_dir = lambda self: config_dir

    app = Adw.Application(application_id="io.github.obaidaalbitar.gsub.window-tests")
    app.register(None)
    win = GsubWindow(application=app)

    # Record toasts/errors while still exercising the real code paths.
    toasts = []
    real_toast = win._show_toast

    def _toast(message):
        toasts.append(message)
        real_toast(message)

    win._show_toast = _toast
    win.toasts = toasts

    errors = []
    real_error = win._show_error

    def _error(message):
        errors.append(message)
        real_error(message)
        visible = win.get_visible_dialog()
        if isinstance(visible, Adw.AlertDialog):
            visible.force_close()

    win._show_error = _error
    win.errors = errors

    player = StubPlayer()
    win.video_player = player

    yield win

    win.destroy()
    GsubWindow._get_config_dir = original_config_dir
    shutil.rmtree(config_dir, ignore_errors=True)


def _pump(count=5):
    """Dispatch pending main-loop events (selection signals, idles)."""
    ctx = GLib.MainContext.default()
    for _ in range(count):
        ctx.iteration(False)


def _write(tmp_path, name, content):
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    return str(path)


def _open(win, tmp_path, name, content):
    path = _write(tmp_path, name, content)
    win.toasts.clear()
    win.errors.clear()
    # This module shares one window; starting a scenario intentionally
    # discards the previous scenario's state. Public save guards are tested
    # separately in test_save_protection.py.
    win.editor_panel.flush_pending_changes()
    if win.document is not None:
        win.document.modified = False
    win._open_file_now(Gio.File.new_for_path(path))
    _pump()
    return path


def _new_document(win):
    win.toasts.clear()
    win._create_new_document()
    _pump()


def _select(win, position):
    win.subtitle_list.select_entry(position)
    _pump()


@pytest.mark.integration
class TestWindowConstruction:
    def test_quality_check_has_one_toolbar_button_with_a_consistent_name(self, window):
        def buttons(widget):
            child = widget.get_first_child()
            while child is not None:
                if isinstance(child, Gtk.Button) and child.get_action_name() == "win.quality-check":
                    yield child
                yield from buttons(child)
                child = child.get_next_sibling()

        editor_header = window.header_start_stack.get_child_by_name("editor")
        quality_buttons = list(buttons(editor_header))
        assert len(quality_buttons) == 1
        assert quality_buttons[0].get_tooltip_text() == "Subtitle Quality Check (Ctrl+Shift+Q)"
        assert list(buttons(window.list_header)) == []

    def test_editor_and_batch_headers_share_compact_file_and_history_groups(self, window):
        editor = window.header_start_stack.get_child_by_name("editor")
        batch = window.header_start_stack.get_child_by_name("batch")
        assert editor.get_spacing() == batch.get_spacing() == 0

        editor_files = editor.get_first_child()
        batch_files = batch.get_first_child()
        assert editor_files.has_css_class("linked")
        assert batch_files.has_css_class("linked")
        assert editor_files.get_spacing() == batch_files.get_spacing() == 0
        assert window.batch_add_button.get_parent() is batch_files
        assert window.batch_add_button.get_icon_name() == "list-add-symbolic"
        assert not window.batch_add_button.get_label()
        assert (
            window.batch_add_button.get_tooltip_text()
            == "Add subtitle files to the batch (Ctrl+Shift+A)"
        )

        for undo, redo, header in (
            (window.undo_button, window.redo_button, editor),
            (window.batch_undo_button, window.batch_redo_button, batch),
        ):
            group = undo.get_parent()
            assert group.get_parent() is header
            assert redo.get_parent() is group
            assert group.has_css_class("linked")
            assert group.get_spacing() == 0
            assert group.get_margin_start() == 6
            assert undo.get_icon_name() == "edit-undo-symbolic"
            assert redo.get_icon_name() == "edit-redo-symbolic"
            assert undo.get_action_name() == "win.undo"
            assert redo.get_action_name() == "win.redo"

    def test_batch_add_icon_keeps_its_add_files_behavior(self, window, monkeypatch):
        invoked = []
        monkeypatch.setattr(window, "_on_batch_add_files", lambda: invoked.append(True))
        # Outside Batch view, win.batch-add-files is disabled.
        assert window.lookup_action("batch-add-files").get_enabled() is False
        window.batch_add_button.emit("clicked")
        assert invoked == []
        window._navigate_to_batch()
        try:
            assert window.lookup_action("batch-add-files").get_enabled() is True
            window.batch_add_button.emit("clicked")
            assert invoked == [True]
        finally:
            window._navigate_to_home()

    def test_key_actions_are_registered(self, window):
        for name in (
            "new", "open", "save", "save-as", "convert-to-srt",
            "convert-to-ass", "undo", "redo", "add-entry", "remove-entry",
            "duplicate-entry", "move-up", "move-down", "insert-above",
            "insert-below", "time-shift", "sort-by-time", "open-video",
            "play-pause", "toggle-video", "select-tracks",
            "seek-to-selection", "batch", "find",
            "replace", "quality-check", "split-entry", "merge-entries", "rebalance-text",
            "about", "show-help-overlay",
        ):
            assert window.lookup_action(name) is not None, name

    def test_starts_on_home_with_empty_editor(self, window):
        assert window.current_view == "home"
        assert window.content_stack.get_visible_child_name() == "home"
        assert window.title_stack.get_visible_child() is window.title_widget
        assert window.list_stack.get_visible_child_name() == "empty"
        assert window.document is None
        assert window.title_widget.get_title() == "Gsub"
        assert window.file_label.get_visible() is False

    def test_document_actions_disabled_without_document(self, window):
        window.document = None
        window._update_document_actions()
        window._update_format_actions()
        # undo/redo enablement is owned by the history state, not the
        # document: an empty history disables them regardless.
        window.command_manager.clear()
        window._update_undo_redo_buttons()

        for name in ("save", "undo", "redo", "add-entry", "sort-by-time"):
            assert window.lookup_action(name).get_enabled() is False, name
        # ASS-only actions are disabled for a missing document too.
        assert window.lookup_action("ass-styles").get_enabled() is False

    def test_accelerators_registered_on_application(self, window):
        app = window.get_application()
        assert "<Control>z" in app.get_accels_for_action("win.undo")
        assert "<Control>j" in app.get_accels_for_action(
            "win.seek-to-selection")
        # Delete is a window key, never an accel: as an accel it would win
        # over the text editor and delete the entry instead of a character.
        assert app.get_accels_for_action("win.remove-entry") == []
        # Actions absent from the shortcuts table get no accel.
        assert app.get_accels_for_action("win.batch") == []


@pytest.mark.integration
class TestNavigation:
    def test_editor_view_without_document_shows_empty_state(self, window):
        window.document = None
        window._navigate_to_editor()

        assert window.current_view == "editor"
        assert window.view_stack.get_visible_child_name() == "editor"
        assert window.content_stack.get_visible_child_name() == "main"
        # The view switcher replaces the window title once views are on screen.
        assert window.title_stack.get_visible_child() is window.view_switcher
        # No dialog, no crash: the list shows its empty placeholder.
        assert window.list_stack.get_visible_child_name() == "empty"
        # The compatibility button is icon-only: the badge stays hidden while
        # there are no issues and the tooltip carries the count.
        assert window.compat_badge.get_visible() is False
        assert window.compat_btn.get_tooltip_text() == "Compatibility Checker (0 issues)"
        assert window.compat_btn.get_sensitive() is False

    def test_batch_navigation(self, window):
        window._navigate_to_batch()
        assert window.current_view == "batch"
        assert window.view_stack.get_visible_child_name() == "batch"
        assert window.content_stack.get_visible_child_name() == "main"
        # The batch status bar describes the empty list.
        assert "No files loaded" in window.status_bar.get_text()

    def test_navigation_action_switches_to_batch_view(self, window):
        assert window.activate_action("win.batch") is True
        assert window.current_view == "batch"
        assert window.view_stack.get_visible_child_name() == "batch"

    def test_switcher_switches_views(self, window):
        window._navigate_to_batch()
        window.view_stack.set_visible_child_name("editor")
        _pump()
        assert window.current_view == "editor"
        assert window.content_stack.get_visible_child_name() == "main"

    def test_file_name_shown_in_footer(self, window, tmp_path):
        _open(window, tmp_path, "footer.srt", SRT_CONTENT)

        assert window.file_label.get_visible() is True
        assert window.file_label.get_text() == "footer.srt"

        window.document.modified = True
        window._update_title()
        assert window.file_label.get_text() == "footer.srt • Modified"

    def test_file_name_hidden_outside_editor(self, window, tmp_path):
        _open(window, tmp_path, "footer.srt", SRT_CONTENT)
        window._navigate_to_batch()

        assert window.file_label.get_visible() is False


@pytest.mark.integration
class TestNewDocument:
    def test_new_creates_empty_srt_document(self, window):
        _new_document(window)

        assert window.document is not None
        assert window.document.format == SubtitleFormat.SRT
        assert window.document.entries == []
        assert window.current_file is None
        assert window.list_stack.get_visible_child_name() == "list"
        assert window.current_view == "editor"
        assert window.status_bar.get_text() == "0 subtitles • SRT format"
        assert window.title_widget.get_title() == "Gsub"
        # Document-dependent actions become available; ASS-only stay off.
        assert window.lookup_action("save").get_enabled() is True
        assert window.lookup_action("ass-styles").get_enabled() is False
        # The player received the new document.
        assert window.video_player.document is window.document

    def test_new_response_discard_replaces_document(self, window, tmp_path):
        _open(window, tmp_path, "old.srt", SRT_CONTENT)
        assert len(window.document.entries) == 3

        window._on_new_response(None, "discard")

        assert window.document.entries == []
        assert window.current_file is None

    def test_new_response_save_writes_then_replaces(self, window, tmp_path):
        path = _open(window, tmp_path, "unsaved.srt", SRT_CONTENT)
        window.document.entries[0].text = "Modified"
        window.document.modified = True

        window._on_new_response(None, "save")

        # The old file was written with the modification...
        saved = open(path, encoding="utf-8").read()
        assert "Modified" in saved
        # ...and a fresh empty document took its place.
        assert window.document.entries == []
        assert window.current_file is None

    def test_new_response_cancel_keeps_document(self, window, tmp_path):
        _open(window, tmp_path, "keep.srt", SRT_CONTENT)

        window._on_new_response(None, "cancel")

        assert len(window.document.entries) == 3

    def test_add_entry_without_document_creates_one(self, window):
        window.document = None
        window._on_add_entry(None, None)

        # Falls through to the new-document flow instead of crashing.
        assert window.document is not None


@pytest.mark.integration
class TestOpenFile:
    def test_open_srt_loads_entries_and_updates_ui(self, window, tmp_path):
        path = _open(window, tmp_path, "movie.srt", SRT_CONTENT)

        assert len(window.document.entries) == 3
        assert window.document.entries[0].text == "First subtitle"
        assert window.current_file == path
        assert window.title_widget.get_title() == "movie.srt"
        assert window.list_stack.get_visible_child_name() == "list"
        assert window.current_view == "editor"
        assert window.status_bar.get_text() == "3 subtitles • SRT format"
        assert any("Opened movie.srt" in t for t in window.toasts)
        # Opening resets the undo history and forwards the document.
        assert window.command_manager.can_undo() is False
        assert window.video_player.document is window.document
        # SRT: no style dropdown, no compat issues.
        assert window.editor_panel.style_row.get_visible() is False
        assert window.styles_button.get_visible() is False
        assert window.compat_issues == []

    def test_open_ass_sets_style_context_and_format_actions(
            self, window, tmp_path):
        _open(window, tmp_path, "movie.ass", ASS_CONTENT)

        assert window.document.format == SubtitleFormat.ASS
        model = window.editor_panel.style_model
        names = [model.get_string(i) for i in range(model.get_n_items())]
        assert names == ["Default"]
        assert window.editor_panel.style_row.get_visible() is True
        assert window.styles_button.get_visible() is True
        style_menu = window.styles_button.get_menu_model()
        assert [style_menu.get_item_attribute_value(i, "action", None).get_string()
                for i in range(style_menu.get_n_items())] == [
            "win.ass-styles", "win.batch-style-props", "win.ass-info"]
        # ASS-only actions come alive.
        for name in ("ass-info", "ass-styles", "bulk-apply-style"):
            assert window.lookup_action(name).get_enabled() is True, name

    def test_open_ass_reports_compatibility_issues(self, window, tmp_path):
        _open(window, tmp_path, "compat.ass", ASS_CONTENT)

        codes = {issue.code for issue in window.compat_issues}
        assert "color.unknown_format" in codes
        assert window.compat_panel.count_label.get_text().startswith(
            f"{len(window.compat_issues)} issue(s)")
        assert any("compatibility issue" in t for t in window.toasts)

    def test_open_unsupported_extension_shows_error(self, window, tmp_path):
        previous = window.document
        _open(window, tmp_path, "old.doc", SRT_CONTENT.replace("\n", " "))

        assert window.document is previous
        assert any("Unsupported file format" in e for e in window.errors)


@pytest.mark.integration
class TestEditAndUndoRedo:
    def test_text_edit_undo_redo_roundtrip(self, window, tmp_path):
        _open(window, tmp_path, "edit.srt", SRT_CONTENT)
        _select(window, 0)
        assert window.editor_panel.current_position == 0

        # Type through the real editor panel (debounced 500 ms). Use a
        # wall-clock deadline: leftover sources from earlier suites can
        # consume iteration budgets before the debounce timeout fires.
        import time
        window.editor_panel.text_buffer.set_text("Edited text")
        ctx = GLib.MainContext.default()
        deadline = time.monotonic() + 5.0
        while window.editor_panel._text_change_timeout_id is not None \
                and time.monotonic() < deadline:
            ctx.iteration(True)

        assert window.document.entries[0].text == "Edited text"
        assert window.document.modified is True
        assert window.title_widget.get_subtitle() == "Modified"
        assert window.command_manager.can_undo() is True
        assert window.undo_button.get_sensitive() is True

        window.toasts.clear()
        window._on_undo(None, None)

        assert window.document.entries[0].text == "First subtitle"
        assert any("Undo: Edit text" in t for t in window.toasts)
        assert window.undo_button.get_sensitive() is False
        assert window.redo_button.get_sensitive() is True

        window._on_redo(None, None)

        assert window.document.entries[0].text == "Edited text"
        assert any("Redo: Edit text" in t for t in window.toasts)

    def test_undo_buttons_reset_on_document_switch(self, window, tmp_path):
        # Regression: opening/creating a document clears the command stack
        # but the header buttons used to stay sensitive afterwards.
        _open(window, tmp_path, "first.srt", SRT_CONTENT)
        _select(window, 0)
        window.command_manager.execute(
            EditTextCommand(window.document, 0, "Edited"))
        # Real handlers refresh the buttons after executing; mirror that
        # since the command manager was driven directly.
        window._update_undo_redo_buttons()
        assert window.undo_button.get_sensitive() is True

        _open(window, tmp_path, "second.srt", SRT_CONTENT)
        assert window.command_manager.can_undo() is False
        assert window.undo_button.get_sensitive() is False
        assert window.redo_button.get_sensitive() is False

        window.command_manager.execute(
            EditTextCommand(window.document, 0, "Edited"))
        _new_document(window)
        assert window.undo_button.get_sensitive() is False

    def test_undo_with_empty_history_is_silent(self, window):
        _new_document(window)
        window.command_manager.clear()
        window.toasts.clear()

        window._on_undo(None, None)
        window._on_redo(None, None)

        assert window.toasts == []

    def test_timing_change_executes_edit_timing_command(
            self, window, tmp_path):
        _open(window, tmp_path, "timing.srt", SRT_CONTENT)

        start = TimeCode.from_milliseconds(1_000)
        end = TimeCode.from_milliseconds(2_750)
        window._on_timing_changed(None, 0, start, end)

        entry = window.document.entries[0]
        assert entry.start_time.total_milliseconds == 1_000
        assert entry.end_time.total_milliseconds == 2_750
        assert window.command_manager.can_undo() is True

    def test_text_and_timing_guards(self, window):
        window.document = None
        # No document: handlers must be silent no-ops.
        window._on_text_changed(None, 0, "x")
        window._on_timing_changed(
            None, 0, TimeCode(0), TimeCode(0))
        window._on_style_changed(None, 0, "Default")
        window._on_position_changed(None, 0, 1, 2, 3)


@pytest.mark.integration
class TestEntryStructureActions:
    def test_add_entry_appends_at_end_without_selection(self, window):
        _new_document(window)

        window.activate_action("win.add-entry")

        assert len(window.document.entries) == 1
        assert window.subtitle_list.get_selected_position() == 0
        assert any("Subtitle added" in t for t in window.toasts)

    def test_add_entry_inserts_after_selection(self, window, tmp_path):
        _open(window, tmp_path, "add.srt", SRT_CONTENT)
        _select(window, 0)

        window._on_add_entry(None, None)

        assert len(window.document.entries) == 4
        assert window.subtitle_list.get_selected_position() == 1

    def test_insert_above_and_below_without_selection_are_noops(
            self, window):
        _new_document(window)
        window._on_insert_above(None, None)
        window._on_insert_below(None, None)

        assert window.document.entries == []

    def test_insert_above_selection(self, window, tmp_path):
        _open(window, tmp_path, "above.srt", SRT_CONTENT)
        _select(window, 1)

        window._on_insert_above(None, None)

        assert len(window.document.entries) == 4
        assert window.subtitle_list.get_selected_position() == 1

    def test_remove_without_selection_is_noop(self, window, tmp_path):
        _open(window, tmp_path, "rm.srt", SRT_CONTENT)
        window.subtitle_list.select_entry(-1)

        window._on_remove_entry(None, None)

        assert len(window.document.entries) == 3
        assert not any("removed" in t for t in window.toasts)

    def test_remove_selected_entry(self, window, tmp_path):
        _open(window, tmp_path, "rm2.srt", SRT_CONTENT)
        _select(window, 1)

        window._on_remove_entry(None, None)

        assert len(window.document.entries) == 2
        assert window.document.entries[0].text == "First subtitle"
        assert window.document.entries[1].text == "Third subtitle"
        assert any("1 subtitle removed" in t for t in window.toasts)
        # Removal is undoable.
        window._on_undo(None, None)
        assert len(window.document.entries) == 3

    def test_remove_selects_next_entry_with_visible_highlight(
            self, window, tmp_path):
        _open(window, tmp_path, "rm-next.srt", SRT_CONTENT)
        _select(window, 1)

        window._on_remove_entry(None, None)
        _pump()

        # The row that moved into the removed slot stays selected, and the
        # selection model agrees with the cached positions, so the highlight
        # is actually visible.
        assert window.subtitle_list.get_selected_positions() == [1]
        bitset = window.subtitle_list.selection_model.get_selection()
        assert [bitset.get_nth(i) for i in range(bitset.get_size())] == [1]
        assert window.editor_panel.current_position == 1
        assert window.lookup_action("remove-entry").get_enabled() is True

    def test_remove_last_entry_selects_previous(self, window, tmp_path):
        _open(window, tmp_path, "rm-last.srt", SRT_CONTENT)
        _select(window, 2)

        window._on_remove_entry(None, None)
        _pump()

        assert window.subtitle_list.get_selected_positions() == [1]
        assert window.editor_panel.current_position == 1

    def test_remove_only_entry_clears_selection(self, window):
        _new_document(window)
        window.activate_action("win.add-entry")
        _pump()

        window._on_remove_entry(None, None)
        _pump()

        assert window.subtitle_list.get_selected_positions() == []
        assert window.lookup_action("remove-entry").get_enabled() is False
        assert window.editor_panel.current_position == -1

    def test_duplicate_without_selection_is_noop(self, window, tmp_path):
        _open(window, tmp_path, "dup.srt", SRT_CONTENT)
        window.subtitle_list.select_entry(-1)

        window._on_duplicate_entry(None, None)

        assert len(window.document.entries) == 3

    def test_duplicate_selected_entry(self, window, tmp_path):
        _open(window, tmp_path, "dup2.srt", SRT_CONTENT)
        _select(window, 2)

        window._on_duplicate_entry(None, None)

        assert len(window.document.entries) == 4
        assert window.document.entries[3].text == "Third subtitle"
        assert any("duplicated" in t for t in window.toasts)

    def test_move_up_down_and_boundaries(self, window, tmp_path):
        _open(window, tmp_path, "move.srt", SRT_CONTENT)

        # At the top: moving up is a no-op.
        _select(window, 0)
        window._on_move_up(None, None)
        assert window.document.entries[0].text == "First subtitle"

        window._on_move_down(None, None)
        assert window.document.entries[0].text == "Second subtitle"
        assert window.subtitle_list.get_selected_position() == 1

        window._on_move_up(None, None)
        assert window.document.entries[0].text == "First subtitle"

        # At the bottom: moving down is a no-op.
        _select(window, 2)
        window._on_move_down(None, None)
        assert window.document.entries[2].text == "Third subtitle"

    def test_structure_actions_without_document_do_not_crash(self, window):
        window.document = None
        window._on_remove_entry(None, None)
        window._on_duplicate_entry(None, None)
        window._on_move_up(None, None)
        window._on_move_down(None, None)


@pytest.mark.integration
class TestListHeaderAndSelectionActions:
    """Entry actions live in the list header and follow the selection."""

    def test_header_hidden_without_document(self, window):
        window.document = None
        window._update_status()

        assert window.list_header.get_visible() is False

    def test_header_count_tracks_document(self, window):
        _new_document(window)

        assert window.list_header.get_visible() is True
        assert window.list_count_label.get_text() == "(0)"

        window.activate_action("win.add-entry")
        assert window.list_count_label.get_text() == "(1)"

    def test_remove_and_duplicate_require_a_selection(self, window, tmp_path):
        _open(window, tmp_path, "sel.srt", SRT_CONTENT)
        window.subtitle_list.select_entry(-1)
        _pump()

        assert window.lookup_action("remove-entry").get_enabled() is False
        assert window.lookup_action("duplicate-entry").get_enabled() is False

        _select(window, 0)

        assert window.lookup_action("remove-entry").get_enabled() is True
        assert window.lookup_action("duplicate-entry").get_enabled() is True

        window.subtitle_list.select_entry(-1)
        _pump()

        assert window.lookup_action("remove-entry").get_enabled() is False
        assert window.lookup_action("duplicate-entry").get_enabled() is False

    def test_selection_actions_disabled_without_document(self, window):
        window.document = None
        window._update_document_actions()

        assert window.lookup_action("remove-entry").get_enabled() is False
        assert window.lookup_action("duplicate-entry").get_enabled() is False


@pytest.mark.integration
class TestSaveDocument:
    def test_save_roundtrip(self, window, tmp_path):
        _open(window, tmp_path, "roundtrip.srt", SRT_CONTENT)
        window.document.entries[1].text = "Changed"
        window.document.modified = True

        out = tmp_path / "saved.srt"
        window.toasts.clear()
        window._save_document(str(out))

        assert out.exists()
        assert window.document.modified is False
        assert window.current_file == str(out)
        assert window.title_widget.get_subtitle() == ""
        assert any("Saved saved.srt" in t for t in window.toasts)

        # Reopening the saved file yields identical entries.
        content = out.read_text(encoding="utf-8")
        assert "Changed" in content
        window.open_file(Gio.File.new_for_path(str(out)))
        assert [e.text for e in window.document.entries] == [
            "First subtitle", "Changed", "Third subtitle"]

    def test_save_without_document_is_noop(self, window, tmp_path):
        window.document = None
        out = tmp_path / "nope.srt"
        window._save_document(str(out))
        assert not out.exists()

    def test_on_save_uses_current_file(self, window, tmp_path):
        path = _open(window, tmp_path, "inplace.srt", SRT_CONTENT)
        window.document.entries[0].text = "Rewritten"

        window._on_save(None, None)

        assert "Rewritten" in open(path, encoding="utf-8").read()


@pytest.mark.integration
class TestSortAndConvert:
    def test_sort_by_time_orders_entries_and_is_undoable(
            self, window, tmp_path):
        _open(window, tmp_path, "unordered.srt", SRT_UNORDERED)
        assert window.document.entries[0].text == "Charlie"

        window.toasts.clear()
        window._on_sort_by_time(None, None)

        assert [e.text for e in window.document.entries] == [
            "Alpha", "Bravo", "Charlie"]
        assert any("sorted by time" in t for t in window.toasts)

        window._on_undo(None, None)
        assert window.document.entries[0].text == "Charlie"

    def test_sort_by_time_without_document_is_noop(self, window):
        window.document = None
        window._on_sort_by_time(None, None)  # must not raise

    def test_time_shift_guards(self, window):
        window.document = None
        window._on_time_shift(None, None)  # no document: nothing happens

        _new_document(window)
        window._on_time_shift(None, None)  # no entries: nothing happens

    def test_convert_guards(self, window):
        window.document = None
        window.toasts.clear()
        window._on_convert_to_srt(None, None)
        assert any("No document loaded" in t for t in window.toasts)

        _new_document(window)
        window.toasts.clear()
        window._on_convert_to_srt(None, None)
        assert any("already in SRT" in t for t in window.toasts)

    def test_convert_response_to_ass_updates_everything(
            self, window, tmp_path):
        path = _open(window, tmp_path, "convert.srt", SRT_CONTENT)

        window.toasts.clear()
        window._on_convert_response("convert", SubtitleFormat.ASS)

        assert window.document.format == SubtitleFormat.ASS
        assert window.lookup_action("ass-styles").get_enabled() is True
        assert window.editor_panel.style_row.get_visible() is True
        assert any("Converted from SRT to ASS" in t for t in window.toasts)
        # A banner suggests saving because the file on disk is now stale.
        assert window.banner.get_revealed() is True
        assert "Format converted" in window.banner.get_title()
        assert window.current_file == path


@pytest.mark.integration
class TestVideoPlayerIntegration:
    def test_load_video_path_reveals_player_and_navigates(
            self, window):
        _new_document(window)
        window.toasts.clear()

        window.load_video_path("/movies/example.mkv")

        assert window.current_video_file == "/movies/example.mkv"
        assert window.video_player.named("load_video") == [
            "/movies/example.mkv"]
        assert window.current_view == "editor"
        assert window.video_visible is True
        assert window.video_container.get_visible() is True
        assert window.video_button.get_active() is True
        assert any("example.mkv" in t for t in window.toasts)

    def test_region_adjusted_commits_undoable_timing_edit(
            self, window, tmp_path):
        _open(window, tmp_path, "region.srt", SRT_CONTENT)

        window._on_region_adjusted(None, 1, 3_000, 4_500)

        entry = window.document.entries[1]
        assert entry.start_time.total_milliseconds == 3_000
        assert entry.end_time.total_milliseconds == 4_500
        assert window.command_manager.can_undo() is True
        assert window.video_player.named("refresh_timeline_regions")

        window._on_undo(None, None)
        assert entry.start_time.total_milliseconds == 2_500

    def test_region_adjusted_noop_when_unchanged(self, window, tmp_path):
        _open(window, tmp_path, "region2.srt", SRT_CONTENT)
        window.command_manager.clear()

        window._on_region_adjusted(None, 0, 500, 2_000)

        assert window.command_manager.can_undo() is False

    def test_region_selected_selects_entry(self, window, tmp_path):
        _open(window, tmp_path, "regionsel.srt", SRT_CONTENT)
        window._on_region_selected(None, 2)
        assert window.subtitle_list.get_selected_position() == 2

    def test_seek_to_selection(self, window, tmp_path):
        _open(window, tmp_path, "seek.srt", SRT_CONTENT)
        _select(window, 1)
        window.current_video_file = "/movies/example.mkv"

        window._on_seek_to_selection(None, None)

        # Entry 1 starts at 2.5 s.
        assert window.video_player.named("seek") == [2.5]

    def test_seek_to_selection_guards(self, window, tmp_path):
        _open(window, tmp_path, "seek2.srt", SRT_CONTENT)
        _select(window, 0)
        window.current_video_file = None
        window.video_player.calls.clear()
        window.toasts.clear()

        window._on_seek_to_selection(None, None)
        assert window.video_player.named("seek") == []

        # With a video but no selection: a toast, not a crash.
        window.current_video_file = "/movies/example.mkv"
        window.subtitle_list.select_entry(-1)
        window._on_seek_to_selection(None, None)
        assert window.video_player.named("seek") == []
        assert any("No subtitle selected" in t for t in window.toasts)

    def test_play_pause_requires_loaded_video(self, window):
        window.current_video_file = None
        window.video_player.calls.clear()
        window._on_play_pause(None, None)
        assert window.video_player.named("toggle_play_pause") == []

        window.current_video_file = "/movies/example.mkv"
        window._on_play_pause(None, None)
        assert len(window.video_player.named("toggle_play_pause")) == 1

    def test_nudge_and_frame_steps_require_loaded_video(self, window):
        window.current_video_file = None
        player = window.video_player
        player.calls.clear()
        player.position = 10.0

        window._on_seek_nudge_back(None, None)
        window._on_frame_step(None, None)
        assert player.calls == []

        window.current_video_file = "/movies/example.mkv"
        window._on_seek_nudge_back(None, None)
        # 10.0 - 0.1 = 9.9
        assert player.named("seek") == [9.9]
        window._on_seek_nudge_forward_large(None, None)
        assert player.named("seek") == [9.9, 14.9]
        window._on_frame_step(None, None)
        assert player.named("frame_step") == [False]
        window._on_frame_back_step(None, None)
        assert player.named("frame_step") == [False, True]

    def test_tracks_ready_dialog_decision(self, window, monkeypatch):
        shown = []
        monkeypatch.setattr(
            window, "_show_track_selection_dialog",
            lambda: shown.append(True))
        player = window.video_player

        # Single audio track, no subtitles: no dialog.
        player.audio_tracks = [{"id": 1}]
        player.subtitle_tracks = []
        window._on_tracks_ready(player)
        assert shown == []

        # Multiple audio tracks: dialog.
        player.audio_tracks = [{"id": 1}, {"id": 2}]
        window._on_tracks_ready(player)
        assert shown == [True]

        # Embedded subtitles: dialog.
        player.audio_tracks = [{"id": 1}]
        player.subtitle_tracks = [{"id": 3}]
        window._on_tracks_ready(player)
        assert len(shown) == 2

    def test_select_tracks_guards(self, window, monkeypatch):
        shown = []
        monkeypatch.setattr(
            window, "_show_track_selection_dialog", lambda: shown.append(True))
        player = window.video_player
        window.toasts.clear()

        window.current_video_file = None
        window._on_select_tracks(None, None)
        assert any("No video loaded" in t for t in window.toasts)

        window.current_video_file = "/movies/example.mkv"
        player.embedded = (False, False)
        window._on_select_tracks(None, None)
        assert any("No embedded tracks" in t for t in window.toasts)

        player.embedded = (True, False)
        window._on_select_tracks(None, None)
        assert shown == [True]


@pytest.mark.unit
class TestWindowKeyLookup:
    """The pure (keyval, state) -> action lookup behind the controller."""

    @pytest.fixture(scope="class")
    def table(self):
        return _window_key_table(window_key_entries())

    def test_plain_keys_match_with_clean_state(self, table):
        for key_name, action in (
            ("space", "win.play-pause"),
            ("period", "win.frame-step"),
            ("comma", "win.frame-back-step"),
            ("Left", "win.seek-nudge-back"),
            ("Right", "win.seek-nudge-forward"),
            ("Delete", "win.remove-entry"),
        ):
            assert _window_key_lookup(
                table, Gdk.keyval_from_name(key_name), 0) == action

    def test_shift_arrows_match_the_large_seeks(self, table):
        assert _window_key_lookup(
            table, Gdk.keyval_from_name("Left"),
            Gdk.ModifierType.SHIFT_MASK) == "win.seek-nudge-back-large"
        assert _window_key_lookup(
            table, Gdk.keyval_from_name("Right"),
            Gdk.ModifierType.SHIFT_MASK) == "win.seek-nudge-forward-large"

    def test_control_held_does_not_match(self, table):
        for key_name in ("space", "period", "comma", "Left", "Right",
                         "Delete"):
            assert _window_key_lookup(
                table, Gdk.keyval_from_name(key_name),
                Gdk.ModifierType.CONTROL_MASK) is None

    def test_shift_held_does_not_match_plain_keys(self, table):
        assert _window_key_lookup(
            table, Gdk.keyval_from_name("space"),
            Gdk.ModifierType.SHIFT_MASK) is None

    def test_unrelated_keyvals_do_not_match(self, table):
        for key_name in ("a", "Return", "Escape"):
            assert _window_key_lookup(
                table, Gdk.keyval_from_name(key_name), 0) is None

    def test_table_covers_exactly_the_window_key_actions(self, table):
        assert set(table.values()) == {
            "win.play-pause", "win.frame-step", "win.frame-back-step",
            "win.seek-nudge-back", "win.seek-nudge-forward",
            "win.seek-nudge-back-large", "win.seek-nudge-forward-large",
            "win.remove-entry"}
        shift = int(Gdk.ModifierType.SHIFT_MASK)
        assert set(table) == {
            (Gdk.keyval_from_name("space"), 0),
            (Gdk.keyval_from_name("KP_Space"), 0),
            (Gdk.keyval_from_name("period"), 0),
            (Gdk.keyval_from_name("comma"), 0),
            (Gdk.keyval_from_name("Left"), 0),
            (Gdk.keyval_from_name("KP_Left"), 0),
            (Gdk.keyval_from_name("Right"), 0),
            (Gdk.keyval_from_name("KP_Right"), 0),
            (Gdk.keyval_from_name("Left"), shift),
            (Gdk.keyval_from_name("KP_Left"), shift),
            (Gdk.keyval_from_name("Right"), shift),
            (Gdk.keyval_from_name("KP_Right"), shift),
            (Gdk.keyval_from_name("Delete"), 0),
            (Gdk.keyval_from_name("KP_Delete"), 0),
        }


@pytest.mark.integration
class TestWindowKeyController:
    """The bubble-phase controller dispatching window-handled keys.

    Real key events are unreliable headless, so the controller's handler is
    invoked directly with the keyvals the signal would deliver. That Space
    no longer intercepts typing in editor_panel.text_view is a property of
    the bubble phase itself — a focused text widget consumes the key before
    the window ever sees it — and needs manual GUI verification.
    """

    def test_window_keys_not_registered_as_accels(self, window):
        app = window.get_application()
        for name in ("play-pause", "frame-step", "frame-back-step",
                     "seek-nudge-back", "seek-nudge-forward",
                     "seek-nudge-back-large", "seek-nudge-forward-large",
                     "remove-entry"):
            assert app.get_accels_for_action(f"win.{name}") == [], name
        # The controller dispatches them from its own lookup table instead.
        assert set(window._window_keys.values()) == {
            "win.play-pause", "win.frame-step", "win.frame-back-step",
            "win.seek-nudge-back", "win.seek-nudge-forward",
            "win.seek-nudge-back-large", "win.seek-nudge-forward-large",
            "win.remove-entry"}

    def test_space_toggles_playback_with_a_video(self, window):
        window._navigate_to_editor()
        window.current_video_file = "/movies/example.mkv"
        window.video_player.calls.clear()

        handled = window._on_window_key_pressed(
            None, Gdk.keyval_from_name("space"), 0, 0)

        assert handled is True
        assert window.video_player.named("toggle_play_pause") == [()]

    def test_space_without_video_is_consumed_but_silent(self, window):
        window._navigate_to_editor()
        window.current_video_file = None
        window.video_player.calls.clear()

        handled = window._on_window_key_pressed(
            None, Gdk.keyval_from_name("space"), 0, 0)

        # Same as the old accel: the key is consumed, the handler no-ops
        # because there is no video to play.
        assert handled is True
        assert window.video_player.calls == []

    def test_period_and_comma_frame_step(self, window):
        window._navigate_to_editor()
        window.current_video_file = "/movies/example.mkv"
        window.video_player.calls.clear()

        assert window._on_window_key_pressed(
            None, Gdk.keyval_from_name("period"), 0, 0) is True
        assert window._on_window_key_pressed(
            None, Gdk.keyval_from_name("comma"), 0, 0) is True
        assert window.video_player.named("frame_step") == [False, True]

    def test_modifier_combos_fall_through(self, window):
        window.current_video_file = "/movies/example.mkv"
        window.video_player.calls.clear()

        combos = (
            Gdk.ModifierType.CONTROL_MASK,
            Gdk.ModifierType.SHIFT_MASK,
            Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK,
        )
        for state in combos:
            handled = window._on_window_key_pressed(
                None, Gdk.keyval_from_name("space"), 0, state)
            assert handled is False, state

        assert window.video_player.calls == []

    def test_unrelated_key_falls_through(self, window):
        assert window._on_window_key_pressed(
            None, Gdk.keyval_from_name("a"), 0, 0) is False

    def test_delete_removes_the_selected_entry(self, window, tmp_path):
        _open(window, tmp_path, "del.srt", SRT_CONTENT)
        _select(window, 0)

        handled = window._on_window_key_pressed(
            None, Gdk.keyval_from_name("Delete"), 0, 0)

        assert handled is True
        assert len(window.document.entries) == 2

    def test_delete_without_document_falls_through(self, window):
        window.document = None
        window._update_document_actions()

        assert window._on_window_key_pressed(
            None, Gdk.keyval_from_name("Delete"), 0, 0) is False


@pytest.mark.integration
class TestSelectTracksWithoutDocument:
    """win.select-tracks needs a loaded video, not a subtitle document."""

    def test_action_enabled_without_document(self, window):
        window._navigate_to_editor()
        window.document = None
        window._update_document_actions()

        assert window.lookup_action("select-tracks").get_enabled() is True
        # The other video actions are not document-gated either.
        for name in ("open-video", "play-pause", "toggle-video"):
            assert window.lookup_action(name).get_enabled() is True, name

    def test_action_still_enabled_with_document(self, window):
        _new_document(window)
        window._update_document_actions()
        assert window.lookup_action("select-tracks").get_enabled() is True

    def test_video_with_audio_only_opens_dialog(self, window, monkeypatch):
        # 1 audio track, 0 embedded subtitles, and no document at all.
        window.document = None
        window._update_document_actions()
        player = window.video_player
        player.audio_tracks = [{"id": 1, "index": 1, "title": "Audio 1"}]
        player.subtitle_tracks = []
        player.embedded = (True, False)
        window.current_video_file = "/movies/example.mkv"

        RecordingTrackDialog.reset()
        monkeypatch.setattr(
            window_module, "TrackSelectionDialog", RecordingTrackDialog)

        assert window.activate_action("win.select-tracks") is True

        assert len(RecordingTrackDialog.created) == 1
        dialog = RecordingTrackDialog.created[0]
        assert len(dialog.audio_tracks) == 1
        assert dialog.subtitle_tracks == []
        assert dialog.presented is True
        assert "tracks-selected" in dialog.connected

    def test_no_video_toasts_instead_of_opening_dialog(self, window,
                                                       monkeypatch):
        window.current_video_file = None
        window.toasts.clear()
        RecordingTrackDialog.reset()
        monkeypatch.setattr(
            window_module, "TrackSelectionDialog", RecordingTrackDialog)

        assert window.activate_action("win.select-tracks") is True

        assert any("No video loaded" in t for t in window.toasts)
        assert RecordingTrackDialog.created == []


@pytest.mark.integration
class TestPlaybackHighlight:
    def test_position_changed_highlights_active_entry(self, window, tmp_path):
        _open(window, tmp_path, "highlight.srt", SRT_CONTENT)
        window._last_highlight_time = 0
        window._active_highlight = -1

        # 1.0 s falls inside the first entry (0.5-2.0 s).
        window._on_player_position_changed(None, 1.0)
        assert window._active_highlight == 0

        # An immediate second update is throttled: no new lookup, no change.
        window._on_player_position_changed(None, 6.0)
        assert window._active_highlight == 0

    def test_position_changed_without_document_is_safe(self, window):
        window.document = None
        window._last_highlight_time = 0
        window._on_player_position_changed(None, 5.0)


@pytest.mark.integration
class TestCompatibilityFixes:
    def test_color_fix_applies_and_refreshes_panel(self, window, tmp_path):
        _open(window, tmp_path, "fixcolor.ass", ASS_CONTENT)
        issue = next(i for i in window.compat_issues
                     if i.code == "color.unknown_format")

        window.toasts.clear()
        window._apply_compat_fix(issue)

        assert window.document.styles[0].primary_color == "&H00FFFFFF"
        assert any("Fixed: color corrected" in t for t in window.toasts)
        # The panel was refreshed: the colour issue is gone.
        assert all(i.code != "color.unknown_format"
                   for i in window.compat_issues)
        # And the fix is undoable.
        window._on_undo(None, None)
        assert window.document.styles[0].primary_color == "notacolor"

    def test_blur_fix_clamps_entry_text(self, window, tmp_path):
        _open(window, tmp_path, "fixblur.ass", ASS_CONTENT)
        issue = next(i for i in window.compat_issues if i.fix
                     and i.fix.get("kind") == "blur")

        window._apply_compat_fix(issue)

        assert "{\\blur(10)}Hello there" in window.document.entries[0].text

    def test_fix_without_document_is_noop(self, window, tmp_path):
        _open(window, tmp_path, "nofix.ass", ASS_CONTENT)
        issue = next(i for i in window.compat_issues
                     if i.code == "color.unknown_format")
        window.document = None
        window._apply_compat_fix(issue)  # must not raise

    def test_srt_documents_have_no_compat_issues(self, window, tmp_path):
        _open(window, tmp_path, "plain.srt", SRT_CONTENT)
        assert window.compat_issues == []
        assert window.compat_btn.get_sensitive() is True

    def test_style_edit_refreshes_compat(self, window, tmp_path):
        # Regression: fixing a style by hand (e.g. ScaleX in the styles
        # dialog) used to leave the stale issue listed until the file was
        # closed and reopened.
        import copy
        from gsub.commands.ass_commands import ReplaceASSHeaderCommand

        content = ASS_CONTENT.replace("100.0,100.0", "5.0,5.0", 1)
        _open(window, tmp_path, "smallscale.ass", content)
        assert any(i.code == "style.small_scale" for i in window.compat_issues)

        styles = [copy.deepcopy(s) for s in window.document.styles]
        styles[0].scale_x = 100.0
        styles[0].scale_y = 100.0
        window.command_manager.execute(ReplaceASSHeaderCommand(
            window.document,
            metadata=window.document.metadata,
            aegisub_project_garbage=getattr(
                window.document, "aegisub_project_garbage", {}),
            styles=styles,
        ))
        window._document_mutated()  # what the styles dialog calls after saving

        assert all(i.code != "style.small_scale" for i in window.compat_issues)

    def test_undo_refreshes_compat(self, window, tmp_path):
        # Undoing a fix must bring the issue back to the panel, not just to
        # the document.
        _open(window, tmp_path, "undo.ass", ASS_CONTENT)
        issue = next(i for i in window.compat_issues
                     if i.code == "color.unknown_format")
        window._apply_compat_fix(issue)
        assert all(i.code != "color.unknown_format"
                   for i in window.compat_issues)

        window._on_undo(None, None)

        assert any(i.code == "color.unknown_format"
                   for i in window.compat_issues)

    def test_entry_removal_refreshes_compat(self, window, tmp_path):
        # The blur issue lives on entry 1; deleting that entry must drop the
        # issue from the panel.
        _open(window, tmp_path, "rm.ass", ASS_CONTENT)
        assert any(i.fix and i.fix.get("kind") == "blur"
                   for i in window.compat_issues)

        window.subtitle_list.select_entry(0)
        window._on_remove_entry(None, None)

        assert all(not (i.fix and i.fix.get("kind") == "blur")
                   for i in window.compat_issues)

    def test_compat_toggle_recomputes_stale_issues(self, window, tmp_path):
        # Safety net: entering the Compatibility page always recomputes, so
        # not even an out-of-band change can leave stale results on screen.
        _open(window, tmp_path, "toggle.ass", ASS_CONTENT)
        window.document.styles[0].primary_color = "&H00FFFFFF"
        assert any(i.code == "color.unknown_format"
                   for i in window.compat_issues)  # stale on purpose

        # The header badge mirrors the issue count before the page opens.
        assert window.compat_btn.get_sensitive() is True
        assert window.compat_badge.get_visible() is True
        assert window.compat_badge.get_text() == str(len(window.compat_issues))

        window._on_compat_toggle(window.compat_btn)

        assert window.content_stack.get_visible_child_name() == "compatibility"
        assert all(i.code != "color.unknown_format"
                   for i in window.compat_issues)
        # On the page the button becomes a back button without a badge.
        assert window.compat_btn.get_sensitive() is True
        assert window.compat_badge.get_visible() is False
        assert window.compat_btn.get_tooltip_text() == "Back to Editor"

        # Leave the window on the editor page for the tests that follow.
        window._on_compat_toggle(window.compat_btn)
        assert window.content_stack.get_visible_child_name() == "main"

    def test_badge_caps_at_9_plus(self, window):
        original_issues = window.compat_issues
        original_document = window.document
        try:
            window.content_stack.set_visible_child_name("main")
            window.document = (original_document if original_document is not None
                               else object())
            window.compat_issues = [object()] * 10
            window._update_compat_button()
            assert window.compat_btn.get_sensitive() is True
            assert window.compat_badge.get_visible() is True
            assert window.compat_badge.get_text() == "9+"
        finally:
            window.compat_issues = original_issues
            window.document = original_document
            window._update_compat_button()

    def test_heavy_ass_document_defers_compat_validation_and_syncs_on_toggle(
            self, window, tmp_path, monkeypatch):
        import time

        # Lower the heavy threshold so the 2-entry ASS fixture exercises the
        # heavy-document async/debounced paths cleanly and quickly.
        monkeypatch.setattr(window_module, "_HEAVY_DOC_THRESHOLD", 1)

        path = _write(tmp_path, "heavy.ass", ASS_CONTENT)
        window.toasts.clear()
        window.errors.clear()
        window.editor_panel.flush_pending_changes()
        if window.document is not None:
            window.document.modified = False
        window._open_file_now(Gio.File.new_for_path(path))

        # Wait for the background validator thread to deliver via GLib.idle_add.
        ctx = GLib.MainContext.default()
        deadline = time.monotonic() + 5.0
        while not window.compat_issues and time.monotonic() < deadline:
            ctx.iteration(False)
            time.sleep(0.01)

        assert any(i.code == "color.unknown_format" for i in window.compat_issues)
        assert window._compat_panel_dirty is True
        assert window.compat_badge.get_visible() is True
        assert window.compat_panel.count_label.get_text().startswith(
            f"{len(window.compat_issues)} issue(s)")
        assert any("compatibility issue" in t for t in window.toasts)

        # Edits on heavy documents debounce compat refresh instead of blocking.
        window._document_mutated()
        first_source = window._compat_timeout_id
        first_gen = window._compat_generation
        assert first_source is not None

        window._document_mutated()
        assert window._compat_generation > first_gen
        assert window._compat_timeout_id is not None

        # Opening the Compatibility page cancels the pending timer and computes
        # fresh results synchronously so the panel is immediately up to date.
        window.document.styles[0].primary_color = "&H00FFFFFF"
        window._on_compat_toggle(window.compat_btn)
        assert window._compat_timeout_id is None
        assert window._compat_panel_dirty is False
        assert all(i.code != "color.unknown_format" for i in window.compat_issues)

        # Return to editor view and ensure switching documents cancels async work.
        window._on_compat_toggle(window.compat_btn)
        gen_before = window._compat_generation
        _new_document(window)
        assert window._compat_generation > gen_before
        assert window.compat_issues == []


@pytest.mark.integration
class TestBatchConfirmDialog:
    """The confirmation dialog the window shows before applying batch ops."""

    @staticmethod
    def _make(window, summary=("Shift times by 500 ms",), file_count=4,
              selected=2, fmt="ASS"):
        from gsub.widgets.batch_confirm_dialog import (
            BatchConfirmDialog,
        )

        return BatchConfirmDialog(
            window,
            file_count=file_count,
            operation_summary=list(summary),
            selected_count=selected,
            format_name=fmt,
        )

    @staticmethod
    def _summary_rows(dialog):
        """ActionRows of the summary group (iteration yields internal boxes)."""
        found = []

        def _walk(widget):
            if isinstance(widget, Adw.ActionRow):
                found.append(widget)
                return
            child = widget.get_first_child()
            while child is not None:
                _walk(child)
                child = child.get_next_sibling()

        _walk(dialog.summary_group)
        return found

    def test_summary_rows_and_counts(self, window):
        dialog = self._make(window)

        rows = self._summary_rows(dialog)
        assert len(rows) == 1
        assert rows[0].get_title() == "Shift times by 500 ms"
        assert dialog.summary_group.get_description() == (
            "Applying to 2 of 4 ASS files")
        assert dialog.files_label.get_label() == "2 files will be modified"

    def test_no_operations_summary(self, window):
        dialog = self._make(window, summary=())

        rows = self._summary_rows(dialog)
        assert [row.get_title() for row in rows] == ["No operations configured"]

    def test_singular_counts(self, window):
        dialog = self._make(window, summary=("x",), file_count=1, selected=1)

        assert dialog.summary_group.get_description() == (
            "Applying to 1 of 1 ASS file")
        assert dialog.files_label.get_label() == "1 file will be modified"

    def test_apply_confirms_and_cancel_does_not(self, window):
        dialog = self._make(window)
        assert dialog.is_confirmed() is False

        dialog.on_apply(None)
        assert dialog.is_confirmed() is True

        other = self._make(window)
        other.on_cancel_clicked(None)
        assert other.is_confirmed() is False


@pytest.mark.integration
@pytest.mark.parametrize("extension", ["srt", "ass"])
def test_real_editing_example_opens_checks_replaces_and_saves(window, tmp_path, extension):
    from pathlib import Path

    from gsub.quality import QualitySettings
    from gsub.search import visible_text

    path = Path(__file__).resolve().parent.parent / "examples" / f"editing_tools_test.{extension}"
    original = path.read_text(encoding="utf-8")
    config = window._load_config()
    config["quality_settings"] = QualitySettings().to_dict()
    window._save_config(config)
    window._open_file_now(Gio.File.new_for_path(str(path)))
    _pump()
    window._on_quality_check(None, None)
    quality = window._quality_dialog
    try:
        assert len(quality.issues) == 10
    finally:
        window._close_document_dialogs()

    _select(window, 15)
    window._on_replace(None, None)
    dialog = window._replace_dialog
    try:
        dialog.search_entry.set_text("ticket")
        assert len(dialog.matches) == 7
        dialog.selection_only.set_active(True)
        dialog.whole_words.set_active(True)
        assert len(dialog.matches) == 3
        dialog.replace_entry.set_text("pass")
        dialog._replace_all()
        assert visible_text(window.document.entries[15].text, window.document.format) == (
            "pass, pass, pass; tickets.")
        output = tmp_path / f"edited.{extension}"
        window._save_document(str(output))
        assert output.exists()
        window._on_undo(None, None)
        assert visible_text(window.document.entries[15].text, window.document.format) == (
            "Ticket, ticket, TICKET; tickets.")
        window._on_redo(None, None)
        assert visible_text(window.document.entries[15].text, window.document.format) == (
            "pass, pass, pass; tickets.")
    finally:
        window._close_document_dialogs()
    assert path.read_text(encoding="utf-8") == original


@pytest.mark.integration
class TestEditingTools:
    @pytest.mark.parametrize("action", ["insert-above", "remove-entry", "duplicate-entry",
                                       "move-up", "move-down", "sort-by-time"])
    def test_structural_actions_flush_pending_edits_to_original_cue(
            self, window, tmp_path, action):
        _open(window, tmp_path, "pending.srt", SRT_CONTENT)
        _select(window, 1)
        window.editor_panel.text_buffer.set_text("Pending edit")
        window.editor_panel.start_milli.set_value(600)
        window.lookup_action(action).activate(None)
        if action == "remove-entry":
            assert [e.text for e in window.document.entries] == ["First subtitle", "Third subtitle"]
            window._on_undo(None, None)
        edited = [entry for entry in window.document.entries if entry.text == "Pending edit"]
        assert edited
        if action == "duplicate-entry":
            assert [entry.start_time.total_milliseconds for entry in edited] == [2600, 5100]
            assert edited[1].duration_ms == 2400
        else:
            assert all(entry.start_time.total_milliseconds == 2600 for entry in edited)
        assert window.document.entries[-1].text != "Pending edit" or action == "move-down"
        _pump()
        assert window.editor_panel._pending_timing_values is None

    def test_multiselect_commits_current_draft_before_disabling_editor(self, window, tmp_path):
        _open(window, tmp_path, "multiselect.srt", SRT_CONTENT)
        _select(window, 0)
        window.editor_panel.text_buffer.set_text("Keep this edit")
        window.editor_panel.start_milli.set_value(600)
        window.subtitle_list.select_entry(1, clear_others=False)
        _pump()
        assert window.document.entries[0].text == "Keep this edit"
        assert window.document.entries[0].start_time.total_milliseconds == 600
        assert window.document.entries[1].text == "Second subtitle"
        assert not window.editor_panel.get_sensitive()
        assert window.editor_panel._multi_positions == [0, 1]

    def test_format_conversion_flushes_draft_and_discards_old_document_history(self, window, tmp_path):
        _open(window, tmp_path, "convert.srt", SRT_CONTENT)
        _select(window, 0)
        window.editor_panel.text_buffer.set_text("Converted draft")
        window._on_convert_response("convert", SubtitleFormat.ASS)
        assert window.document.entries[0].text == "Converted draft"
        assert window.document.format == SubtitleFormat.ASS
        assert not window.command_manager.can_undo()

    def test_save_as_conversion_flushes_and_updates_preview_document(self, window, tmp_path):
        from types import SimpleNamespace

        _open(window, tmp_path, "before.srt", SRT_CONTENT)
        _select(window, 0)
        window.editor_panel.text_buffer.set_text("Saved draft")
        output = tmp_path / "after.ass"
        chooser = SimpleNamespace(save_finish=lambda _result: Gio.File.new_for_path(str(output)))
        window._on_save_as_response(chooser, None)
        assert output.exists()
        assert "Saved draft" in output.read_text()
        assert window.video_player.document is window.document
        assert not window.command_manager.can_undo()

    def test_split_flushes_pending_text_and_roundtrips(self, window, tmp_path):
        _open(window, tmp_path, "split.srt", SRT_CONTENT)
        _select(window, 0)
        window.editor_panel.text_buffer.set_text("Hello world")
        window.editor_panel.text_buffer.place_cursor(
            window.editor_panel.text_buffer.get_iter_at_offset(5))
        window._on_split_entry(None, None)
        assert [e.text for e in window.document.entries[:2]] == ["Hello", "world"]
        assert len(window.document.entries) == 4
        window._on_undo(None, None)
        assert len(window.document.entries) == 3
        assert window.document.entries[0].text == "Hello world"
        window._on_redo(None, None)
        assert [e.text for e in window.document.entries[:2]] == ["Hello", "world"]

    def test_split_uses_video_position_when_inside_cue(self, window, tmp_path):
        _open(window, tmp_path, "playhead.srt", SRT_CONTENT)
        _select(window, 0)
        window.current_video_file = "preview.mp4"
        window.video_player.position = 1.2
        try:
            window.editor_panel.text_buffer.place_cursor(
                window.editor_panel.text_buffer.get_iter_at_offset(5))
            window._on_split_entry(None, None)
            assert window.document.entries[0].end_time.total_milliseconds == 1200
            assert window.document.entries[1].start_time.total_milliseconds == 1200
        finally:
            window.current_video_file = None

    def test_merge_selection_and_undo(self, window, tmp_path):
        _open(window, tmp_path, "merge.srt", SRT_CONTENT)
        _select(window, 0)
        window.subtitle_list.select_entry(1, clear_others=False)
        _pump()
        assert window.lookup_action("merge-entries").get_enabled()
        assert not window.lookup_action("split-entry").get_enabled()
        window._on_merge_entries(None, None)
        assert len(window.document.entries) == 2
        assert window.document.entries[0].text == "First subtitle\nSecond subtitle"
        assert window.document.entries[0].end_time.total_milliseconds == 5000
        window._on_undo(None, None)
        assert [e.text for e in window.document.entries] == [
            "First subtitle", "Second subtitle", "Third subtitle"]

    def test_rebalance_and_replace_are_independent_undo_steps(self, window, tmp_path):
        from gsub.search import build_replace_command, find_matches

        text = "This is a much longer subtitle that needs a balanced line break for comfortable reading"
        _open(window, tmp_path, "rebalance.srt", SRT_CONTENT.replace("First subtitle", text))
        _select(window, 0)
        window._on_rebalance_text(None, None)
        balanced = window.document.entries[0].text
        assert len(balanced.splitlines()) == 2
        command = build_replace_command(window.document, find_matches(window.document, "subtitle"), "caption")
        window._execute_edit_command(command)
        assert "caption" in window.document.entries[0].text
        window._on_undo(None, None)
        assert window.document.entries[0].text == balanced
        window._on_undo(None, None)
        assert window.document.entries[0].text == text

    def test_quality_action_saves_limits_and_navigates(self, window, tmp_path):
        _open(window, tmp_path, "quality.srt", SRT_CONTENT)
        window._on_quality_check(None, None)
        dialog = window._quality_dialog
        assert dialog.document is window.document
        dialog.max_cps_row.set_value(1)
        assert window._load_config()["quality_settings"]["max_cps"] == 1
        assert any(issue.code == "text.reading_speed" for issue in dialog.issues)
        window.current_video_file = "preview.mp4"
        try:
            window._select_issue_entry(1)
            assert window.subtitle_list.get_selected_position() == 1
            assert window.video_player.position == 2.5
            assert window._quality_dialog is dialog
            assert window.review_stack.get_visible_child_name() == "quality"
        finally:
            window.current_video_file = None
            window._close_document_dialogs()

    def test_find_replace_action_flushes_and_preserves_selection_scope(self, window, tmp_path):
        _open(window, tmp_path, "replace.srt", SRT_CONTENT)
        _select(window, 0)
        window.editor_panel.text_buffer.set_text("First First")
        window._on_replace(None, None)
        dialog = window._replace_dialog
        try:
            assert dialog.selected_positions == (0,)
            dialog.search_entry.set_text("First")
            dialog.replace_entry.set_text("Changed")
            dialog.selection_only.set_active(True)
            dialog._replace_all()
            assert window.document.entries[0].text == "Changed Changed"
            window._on_undo(None, None)
            assert window.document.entries[0].text == "First First"
            assert len(dialog.matches) == 2
        finally:
            window._close_document_dialogs()


@pytest.mark.integration
class TestBatchUndoRedo:
    @staticmethod
    def _prepare(window, tmp_path, content=SRT_CONTENT, suffix="srt"):
        window.batch_file_list.clear()
        window.batch_operations.reset()
        paths = [_write(tmp_path, f"batch{i}.{suffix}", content) for i in range(2)]
        window._add_batch_files([Gio.File.new_for_path(path) for path in paths])
        window._navigate_to_batch()
        return window.batch_file_list.get_all_files()

    @staticmethod
    def _apply(window, offset):
        from types import SimpleNamespace

        window.batch_operations.offset_row.set_value(offset)
        window._on_batch_confirm_closed(SimpleNamespace(is_confirmed=lambda: True),
                                        window.batch_file_list.get_selected_files())

    def test_batch_roundtrip_is_separate_from_editor_history(self, window, tmp_path):
        _open(window, tmp_path, "editor.srt", SRT_CONTENT)
        _select(window, 0)
        window._on_text_changed(None, 0, "Editor change")
        items = self._prepare(window, tmp_path)
        self._apply(window, -1000)
        assert all(it.document.entries[0].start_time.total_milliseconds == 0 for it in items)
        assert window.batch_undo_button.get_sensitive()
        window._on_undo(None, None)
        assert all(it.document.entries[0].start_time.total_milliseconds == 500 for it in items)
        assert not any(it.modified or it.document.modified for it in items)
        assert window.document.entries[0].text == "Editor change"
        assert window.batch_redo_button.get_sensitive()
        window._on_redo(None, None)
        assert all(it.modified for it in items)
        window._navigate_to_editor()
        window._on_undo(None, None)
        assert window.document.entries[0].text == "First subtitle"
        assert all(it.modified for it in items)

    def test_batch_undo_after_save_marks_modified_and_redo_returns_clean(self, window, tmp_path):
        items = self._prepare(window, tmp_path)
        self._apply(window, 1000)
        window._on_batch_save_all()
        assert not any(it.modified for it in items)
        window._on_undo(None, None)
        assert all(it.modified for it in items)
        # Undo changes in-memory subtitles; explicit saves control disk writes.
        assert all("00:00:01,500" in open(it.file_path).read() for it in items)
        window._on_redo(None, None)
        assert not any(it.modified for it in items)

    def test_batch_selection_and_removal_history_boundary(self, window, tmp_path):
        items = self._prepare(window, tmp_path)
        items[1].selected = False
        self._apply(window, 1000)
        assert items[0].modified and not items[1].modified
        window._on_undo(None, None)
        self._apply(window, 2000)
        assert not window.batch_command_manager.can_redo()
        window.batch_file_list.remove_file(items[1])
        # Removing an untouched file preserves history for the remaining file.
        assert window.batch_command_manager.can_undo()
        assert window.lookup_action("undo").get_enabled()
        # Removing the modified file prunes the command that referenced it.
        window.batch_file_list.remove_file(items[0])
        assert not window.batch_command_manager.can_undo()
        assert not window.lookup_action("undo").get_enabled()
        window._navigate_to_editor()

    def test_batch_modified_badge_tracks_undo(self, window, tmp_path):
        from gsub.widgets.batch_file_list import BatchFileRow

        items = self._prepare(window, tmp_path)
        row = BatchFileRow()
        row.bind(items[0], lambda _item: None)
        assert not row.modified_icon.get_visible()
        self._apply(window, 1000)
        assert row.modified_icon.get_visible()
        window._on_undo(None, None)
        assert not row.modified_icon.get_visible()
        row.unbind()
        window._navigate_to_editor()

    def test_ass_batch_undo_restores_style_resolution_and_timing(self, window, tmp_path):
        import copy

        items = self._prepare(window, tmp_path, ASS_CONTENT, "ass")
        original = [copy.deepcopy(it.document) for it in items]
        panel = window.batch_operations
        panel.res_enable_switch.set_active(True)
        panel.res_width_row.set_value(1920)
        panel.res_height_row.set_value(1080)
        panel.style_props.fontsize_check.set_active(True)
        panel.style_props.fontsize_row.set_value(42)
        self._apply(window, 1000)
        for it in items:
            assert it.document.metadata["PlayResX"] == "1920"
            assert it.document.styles[0].fontsize == 42
            assert it.document.entries[0].start_time.total_milliseconds == 2000
        window._on_undo(None, None)
        assert [it.document for it in items] == original
        window._on_redo(None, None)
        assert all(it.document.styles[0].fontsize == 42 for it in items)
        window._navigate_to_editor()


@pytest.mark.integration
class TestBatchRenameDialog:
    """The naming-pattern dialog shown before batch "Save All As…" writes."""

    @staticmethod
    def _make(window, filenames=("ep01.srt", "ep02.srt")):
        from gsub.widgets.batch_rename_dialog import BatchRenameDialog

        return BatchRenameDialog(window, filenames=list(filenames))

    @staticmethod
    def _row_titles(dialog):
        found = []

        def _walk(widget):
            if isinstance(widget, Adw.ActionRow):
                found.append(widget.get_title())
                return
            child = widget.get_first_child()
            while child is not None:
                _walk(child)
                child = child.get_next_sibling()

        _walk(dialog.preview_group)
        return found

    def test_default_pattern_keeps_names_and_enables_save(self, window):
        dialog = self._make(window)

        assert dialog.get_output_names() == ["ep01.srt", "ep02.srt"]
        assert dialog.save_button.get_sensitive() is True
        assert self._row_titles(dialog) == ["ep01.srt", "ep02.srt"]

    def test_pattern_edit_updates_preview(self, window):
        dialog = self._make(window)

        dialog.pattern_row.set_text("test file S01E")
        assert dialog.get_output_names() == [
            "test file S01E01.srt", "test file S01E02.srt"]

        titles = self._row_titles(dialog)
        assert titles == ["test file S01E01.srt", "test file S01E02.srt"]

    def test_pattern_with_placeholder_substitutes(self, window):
        dialog = self._make(window)

        dialog.pattern_row.set_text("{name}_fixed")
        assert dialog.get_output_names() == ["ep01_fixed.srt", "ep02_fixed.srt"]

    def test_colliding_names_block_save(self, window):
        dialog = self._make(window, filenames=("ep01.srt", "ep01.srt"))

        # Same original basename twice -> identical expanded names.
        dialog.pattern_row.set_text("{name}")
        assert dialog.save_button.get_sensitive() is False

        # Numbered base names are unique even for duplicate basenames.
        dialog.pattern_row.set_text("test file")
        assert dialog.save_button.get_sensitive() is True

    def test_long_batches_are_summarized(self, window):
        names = [f"ep{i:02d}.srt" for i in range(10)]
        dialog = self._make(window, filenames=names)

        titles = self._row_titles(dialog)
        assert len(titles) == dialog.PREVIEW_LIMIT + 1
        assert titles[-1] == "…and 2 more"

    def test_save_confirms_and_cancel_does_not(self, window):
        dialog = self._make(window)
        assert dialog.is_confirmed() is False

        dialog.on_save(None)
        assert dialog.is_confirmed() is True

        other = self._make(window)
        other.on_cancel_clicked(None)
        assert other.is_confirmed() is False


@pytest.mark.integration
class TestM5WindowIntegration:
    """End-to-end integration tests for Milestone 5 wiring."""

    def test_preferences_live_sync(self, window):
        from gsub.preferences import AppPreferences

        assert window.lookup_action("preferences") is not None
        prefs = AppPreferences(
            timeline_snap_enabled=False,
            timeline_auto_follow=False,
            text_undo_coalesce_ms=250,
            highlight_quality_issues_live=False,
            default_new_format="vtt",
        )
        window._apply_preferences(prefs)
        assert window._preferences.text_undo_coalesce_ms == 250
        assert ("set_timeline_preferences", False, False) in window.video_player.calls
        assert window.editor_panel._highlight_quality_live is False

        window._create_new_document()
        assert window.document.format == SubtitleFormat.VTT

    def test_recent_files_and_home_action(self, window, tmp_path):
        from gsub.preferences import get_recent_files

        _open(window, tmp_path, "recent.srt", SRT_CONTENT)
        assert window.current_view == "editor"
        items = get_recent_files(config_dir=window._get_config_dir())
        assert any(it["path"].endswith("recent.srt") and it["kind"] == "subtitle" for it in items)

        window.load_video_path(str(tmp_path / "clip.mkv"))
        items = get_recent_files(config_dir=window._get_config_dir())
        assert any(it["path"].endswith("clip.mkv") and it["kind"] == "video" for it in items)

        window.activate_action("win.home", None)
        assert window.current_view == "home"
        assert not window.lookup_action("save").get_enabled()
        assert not window.lookup_action("undo").get_enabled()

        window._on_clear_recent_requested()
        assert get_recent_files(config_dir=window._get_config_dir()) == []
        assert len(window.home_screen._recent_rows) == 0

    def test_view_scoped_action_isolation(self, window, tmp_path):
        window.batch_file_list.clear()
        _open(window, tmp_path, "scope.srt", SRT_CONTENT)
        assert window.lookup_action("add-entry").get_enabled()
        assert window.lookup_action("sort-by-time").get_enabled()

        window._navigate_to_batch()
        assert not window.lookup_action("add-entry").get_enabled()
        assert not window.lookup_action("sort-by-time").get_enabled()
        assert not window.lookup_action("save").get_enabled()
        assert not window.lookup_action("save-as").get_enabled()

        p = tmp_path / "b.srt"
        p.write_text(SRT_CONTENT, encoding="utf-8")
        window._add_batch_files([Gio.File.new_for_path(str(p))])
        assert window.lookup_action("save-as").get_enabled()
        assert not window.lookup_action("save").get_enabled()
        assert window.lookup_action("replace").get_enabled()

        window.batch_file_list.clear()
        window._navigate_to_editor()
        assert window.lookup_action("add-entry").get_enabled()

    def test_selection_action_boundaries(self, window, tmp_path):
        _open(window, tmp_path, "sel.srt", SRT_CONTENT)
        window.subtitle_list.select_entry(-1)
        _pump()
        assert not window.lookup_action("insert-above").get_enabled()
        assert not window.lookup_action("move-up").get_enabled()
        assert not window.lookup_action("move-down").get_enabled()
        assert window.lookup_action("sort-by-time").get_enabled()
        assert window.lookup_action("time-shift").get_enabled()

        _select(window, 0)
        assert window.lookup_action("insert-above").get_enabled()
        assert not window.lookup_action("move-up").get_enabled()
        assert window.lookup_action("move-down").get_enabled()

        _select(window, 2)
        assert window.lookup_action("move-up").get_enabled()
        assert not window.lookup_action("move-down").get_enabled()

    def test_multi_cue_move_and_ass_metadata(self, window, tmp_path):
        ass_3 = ASS_CONTENT + "\nDialogue: 0,0:00:05.00,0:00:06.00,Default,,0,0,0,,Third line\n"
        _open(window, tmp_path, "meta.ass", ass_3)
        _select(window, 0)
        window._on_entry_metadata_changed(None, 0, 3, "Alice", "Scroll")
        assert window.document.entries[0].layer == 3
        assert window.document.entries[0].actor == "Alice"
        assert window.document.entries[0].effect == "Scroll"

        window.subtitle_list.select_entry(1, clear_others=False)
        _pump()
        assert window.editor_panel.get_sensitive()
        window._on_multi_metadata_changed(None, [0, 1], 2, "Bob", "")
        assert window.document.entries[0].actor == "Bob"
        assert window.document.entries[1].actor == "Bob"

        window.activate_action("win.move-down", None)
        assert [e.text for e in window.document.entries] == [
            "Third line",
            "{\\blur(99)}Hello there",
            "Second line",
        ]
        window._on_undo(None, None)
        assert [e.text for e in window.document.entries] == [
            "{\\blur(99)}Hello there",
            "Second line",
            "Third line",
        ]

    def test_timing_tools_and_text_transforms(self, window, tmp_path):
        overlapping = (
            "1\n00:00:01,000 --> 00:00:03,000\nhello world\n\n"
            "2\n00:00:02,000 --> 00:00:04,000\n<i>(SIGH)</i> second\n"
        )
        _open(window, tmp_path, "tools.srt", overlapping)
        window.activate_action("win.resolve-overlaps", None)
        assert window.document.entries[0].end_time.total_milliseconds <= 2000

        window.subtitle_list.select_entry(0)
        _pump()
        window.activate_action("win.transform-case-upper", None)
        assert window.document.entries[0].text == "HELLO WORLD"

        window.subtitle_list.select_entry(1)
        _pump()
        window.activate_action("win.strip-tags", None)
        window.activate_action("win.strip-sdh", None)
        assert window.document.entries[1].text.strip() == "second"

    def test_timeline_multi_adjust_create_and_playhead_cue(self, window, tmp_path):
        _open(window, tmp_path, "tl.srt", SRT_CONTENT)
        window.current_video_file = str(tmp_path / "v.mkv")
        window.video_player.position = 5.0
        window._update_document_actions()

        window._on_regions_adjusted(None, [(0, 600, 2100), (1, 3100, 4600)])
        assert window.document.entries[0].start_time.total_milliseconds == 600
        assert window.document.entries[1].end_time.total_milliseconds == 4600
        window._on_undo(None, None)
        assert window.document.entries[0].start_time.total_milliseconds == 500

        window._on_region_created(None, 2200, 2900)
        assert len(window.document.entries) == 4
        window.activate_action("win.create-cue-at-playhead", None)
        assert len(window.document.entries) == 5
        assert any(e.start_time.total_milliseconds == 5000 for e in window.document.entries)

    def test_vtt_save_and_encoding_reopen(self, window, tmp_path):
        _open(window, tmp_path, "sample.vtt", "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nHello VTT\n")
        assert window.document.format == SubtitleFormat.VTT

        out_vtt = tmp_path / "out.vtt"
        assert window._save_document(str(out_vtt))
        assert "WEBVTT" in out_vtt.read_text(encoding="utf-8")

        cp_path = tmp_path / "cp1252.srt"
        cp_path.write_bytes("1\n00:00:01,000 --> 00:00:02,000\nCafé\n".encode("cp1252"))
        window.document.modified = False
        window.open_file(Gio.File.new_for_path(str(cp_path)))
        assert window._reopen_with_encoding("cp1252")
        assert "Café" in window.document.entries[0].text

    def test_track_selection_indices_and_media_error(self, window, tmp_path, monkeypatch):
        from types import SimpleNamespace

        dialog = SimpleNamespace(
            get_extract_selected=lambda: False,
            close=lambda: None,
        )
        window._on_tracks_selected(dialog, 0, -1)
        assert ("set_audio_track", 0) in window.video_player.calls
        window._on_tracks_selected(dialog, -1, -1)
        assert ("set_audio_track", -1) in window.video_player.calls

        errors = []
        monkeypatch.setattr(window, "_show_error", errors.append)
        window._on_media_error(None, "Broken video")
        assert errors == ["Broken video"]

    def test_compat_fix_all_and_srt_validation(self, window, tmp_path):
        bad_srt = "1\n00:00:01,000 --> 00:00:02,000\n<i>Unclosed tag in SRT\n"
        _open(window, tmp_path, "tags.srt", bad_srt)
        assert any(i.code == "srt.unbalanced_tags" for i in window.compat_issues)

        bad_ass = (
            ASS_CONTENT
            .replace("100.0,100.0,0.0,0.0", "100.0,100.0,5.0,0.0")
            .replace("Second line", "مرحبا")
        )
        _open(window, tmp_path, "fixall.ass", bad_ass)
        assert any(i.fix and i.fix.get("kind") == "spacing" for i in window.compat_issues)
        assert any(i.fix and i.fix.get("kind") == "color" for i in window.compat_issues)
        assert any(i.fix and i.fix.get("kind") == "blur" for i in window.compat_issues)
        window._apply_all_compat_fixes()
        assert not any(i.fix for i in window.compat_issues)

    def test_batch_combined_ass_ssa_and_target_paths_conflict(self, window, tmp_path):
        ass_file = tmp_path / "a.ass"
        ssa_file = tmp_path / "b.ssa"
        ass_file.write_text(ASS_CONTENT, encoding="utf-8")
        ssa_file.write_text(ASS_CONTENT, encoding="utf-8")
        window._navigate_to_batch()
        added = window._add_batch_files([
            Gio.File.new_for_path(str(ass_file)),
            Gio.File.new_for_path(str(ssa_file)),
        ])
        assert added == 2

        out_dir = tmp_path / "out"
        out_dir.mkdir()
        target_a = out_dir / "a.ass"
        _open(window, tmp_path, str(target_a), ASS_CONTENT)
        window.document.entries[0].text = "Editor dirty copy"
        window.document.modified = True
        items = window.batch_file_list.get_all_files()
        with pytest.raises(ValueError):
            window._batch_save_plan(items, target_paths={id(items[0]): str(target_a)})
        window.batch_file_list.clear()
        assert window.batch_format is None

    def test_find_replace_live_selection_tracking_across_select_entry(self, window, tmp_path):
        _open(window, tmp_path, "fr_live.srt", SRT_CONTENT)
        window.subtitle_list.select_entry(0)
        _pump()

        window._on_replace(None, None)
        dialog = window._replace_dialog
        assert dialog is not None
        try:
            dialog.search_entry.set_text("subtitle")
            dialog.selection_only.set_active(True)
            _pump()
            assert [m.position for m in dialog.matches] == [0]

            window.subtitle_list.select_entry(1)
            _pump()
            assert dialog.selection_only.get_active() is True
            assert [m.position for m in dialog.matches] == [1]
        finally:
            dialog.close()

    def test_save_selected_as_overwrite_dialog_and_row_updates(
        self, window, tmp_path, monkeypatch
    ):
        from types import SimpleNamespace
        from gsub.widgets.batch_file_list import BatchFileRow

        window.batch_file_list.clear()
        window.batch_operations.reset()
        window.batch_command_manager.clear()

        src_dir = tmp_path / "src"
        out_dir = tmp_path / "out"
        src_dir.mkdir()
        out_dir.mkdir()
        src = src_dir / "ep01.srt"
        src.write_text(SRT_CONTENT, encoding="utf-8")
        existing = out_dir / "ep01.srt"
        existing.write_text("stale content", encoding="utf-8")

        window._add_batch_files([Gio.File.new_for_path(str(src))])
        window._navigate_to_batch()
        item = window.batch_file_list.get_all_files()[0]
        row = BatchFileRow()
        row.bind(item, lambda _it: None)

        window.batch_operations.offset_row.set_value(500)
        window._on_batch_confirm_closed(
            SimpleNamespace(is_confirmed=lambda: True), [item]
        )
        assert item.modified is True
        assert window.batch_save_btn.get_sensitive() is True
        assert window.batch_undo_button.get_sensitive() is True

        rename_dialogs = []
        alerts = []

        class FakeAlert:
            def __init__(self, heading, body):
                self.heading = heading
                self.body = body
                self.responses = {}
                alerts.append(self)

            def add_response(self, rid, label):
                self.responses[rid] = label

            def set_response_appearance(self, *args):
                pass

            def set_default_response(self, *args):
                pass

            def set_close_response(self, *args):
                pass

            def choose(self, parent, cancellable, cb):
                self._cb = cb

            def choose_finish(self, task):
                return task

        monkeypatch.setattr(window_module.Adw.AlertDialog, "new", FakeAlert)
        orig_rename_cls = window_module.BatchRenameDialog

        def capture_rename(*args, **kwargs):
            dlg = orig_rename_cls(*args, **kwargs)
            rename_dialogs.append(dlg)
            return dlg

        monkeypatch.setattr(orig_rename_cls, "present", lambda self, *a: None)
        monkeypatch.setattr(orig_rename_cls, "close", lambda self: self.emit("closed"))
        monkeypatch.setattr(window_module, "BatchRenameDialog", capture_rename)

        folder_dialog = SimpleNamespace(
            select_folder_finish=lambda _res: Gio.File.new_for_path(str(out_dir))
        )
        window._on_batch_save_dir_selected(folder_dialog, None, [item])
        assert len(rename_dialogs) == 1
        rename_dlg = rename_dialogs[0]
        assert rename_dlg.get_disk_collisions() == ["ep01.srt"]

        rename_dlg.on_save(None)
        _pump()
        assert len(alerts) == 1
        assert "ep01.srt" in alerts[0].body
        assert existing.read_text(encoding="utf-8") == "stale content"

        # Cancel leaves file untouched and modified state intact.
        alerts[0]._cb(alerts[0], "cancel")
        assert existing.read_text(encoding="utf-8") == "stale content"
        assert item.modified is True

        # Re-open and confirm Overwrite writes new destination and updates BatchFileRow.
        window._on_batch_save_dir_selected(folder_dialog, None, [item])
        rename_dialogs[-1].on_save(None)
        _pump()
        alerts[-1]._cb(alerts[-1], "overwrite")
        assert item.modified is False
        assert item.file_path == str(existing)
        assert row.get_title() == "ep01.srt"
        assert row.get_subtitle() == str(existing)
        assert "00:00:01,000" in existing.read_text(encoding="utf-8")
        assert window.batch_save_btn.get_sensitive() is False
        assert window.batch_undo_button.get_sensitive() is True
        row.unbind()
        window.batch_file_list.clear()

    def test_batch_format_conversion_updates_extension_and_undo_restores(
        self, window, tmp_path, monkeypatch
    ):
        from types import SimpleNamespace
        from gsub.widgets.batch_file_list import BatchFileRow

        window.batch_file_list.clear()
        window.batch_operations.reset()
        window.batch_command_manager.clear()

        src = tmp_path / "episode.srt"
        src.write_text(SRT_CONTENT, encoding="utf-8")
        window._add_batch_files([Gio.File.new_for_path(str(src))])
        window._navigate_to_batch()
        item = window.batch_file_list.get_all_files()[0]
        row = BatchFileRow()
        row.bind(item, lambda _it: None)

        # Select ASS (.ass) in target_format_row (index 2).
        window.batch_operations.target_format_row.set_selected(2)
        window._on_batch_confirm_closed(
            SimpleNamespace(is_confirmed=lambda: True), [item]
        )
        assert item.document.format == SubtitleFormat.ASS
        assert item.file_path == str(tmp_path / "episode.ass")
        assert item.filename == "episode.ass"
        assert row.get_title() == "episode.ass"
        assert "ASS format" in window.status_bar.get_text()

        # Save Selected As… defaults to .ass extension.
        out_dir = tmp_path / "out_ass"
        out_dir.mkdir()
        captured_renames = []
        orig_rename_cls = window_module.BatchRenameDialog

        def capture_rename(*args, **kwargs):
            dlg = orig_rename_cls(*args, **kwargs)
            captured_renames.append(dlg)
            return dlg

        monkeypatch.setattr(orig_rename_cls, "present", lambda self, *a: None)
        monkeypatch.setattr(orig_rename_cls, "close", lambda self: self.emit("closed"))
        monkeypatch.setattr(window_module, "BatchRenameDialog", capture_rename)
        folder_dialog = SimpleNamespace(
            select_folder_finish=lambda _res: Gio.File.new_for_path(str(out_dir))
        )
        window._on_batch_save_dir_selected(folder_dialog, None, [item])
        assert captured_renames[0].get_output_names() == ["episode.ass"]

        # Undo restores .srt path, format, and clean state.
        window._on_undo(None, None)
        assert item.document.format == SubtitleFormat.SRT
        assert item.file_path == str(src)
        assert row.get_title() == "episode.srt"
        assert item.modified is False
        row.unbind()
        window.batch_file_list.clear()

    def test_utf8_bom_reopen_and_utf16le_bom_export_roundtrip(self, window, tmp_path):
        import codecs

        bom_ass = codecs.BOM_UTF8 + ASS_CONTENT.encode("utf-8")
        bom_path = tmp_path / "bom.ass"
        bom_path.write_bytes(bom_ass)
        window._open_file_now(Gio.File.new_for_path(str(bom_path)))
        assert window._reopen_with_encoding("utf-8") is True
        assert window.document.format == SubtitleFormat.ASS
        assert len(window.document.entries) == 2

        utf16_out = tmp_path / "exported_u16.srt"
        _open(window, tmp_path, "src.srt", SRT_CONTENT)
        assert window._save_document(str(utf16_out), encoding="utf-16-le") is True
        raw_out = utf16_out.read_bytes()
        assert raw_out.startswith(codecs.BOM_UTF16_LE)

        # Reopen with auto-detection cleanly decodes the exported UTF-16-LE BOM file.
        window._open_file_now(Gio.File.new_for_path(str(utf16_out)), encoding="auto")
        assert window.document.encoding == "utf-16-le"
        assert [e.text for e in window.document.entries] == [
            "First subtitle", "Second subtitle", "Third subtitle"
        ]

    def test_find_replace_highlight_maps_ass_raw_and_srt_visible(self, window, tmp_path):
        ass_tagged = ASS_CONTENT.replace("{\\blur(99)}Hello there", "{\\i1}Hello world")
        _open(window, tmp_path, "hl.ass", ass_tagged)
        _select(window, 0)
        window._on_replace(None, None)
        dialog = window._replace_dialog
        try:
            # ASS raw search: "{\i1}" (5 chars) is stripped in EditorPanel buffer.
            dialog.field_dropdown.set_selected(1)  # "raw"
            dialog.search_entry.set_text("world")
            _pump()
            assert dialog.matches and dialog.matches[0].field == "raw"
            start_it, end_it = window.editor_panel.text_buffer.get_bounds()
            assert window.editor_panel.text_buffer.get_text(start_it, end_it, False) == "Hello world"
            # Verify highlight tag covers "world" at (6, 11) in clean buffer.
            tag = window.editor_panel._match_tag
            assert window.editor_panel.text_buffer.get_iter_at_offset(6).starts_tag(tag)
            assert window.editor_panel.text_buffer.get_iter_at_offset(11).ends_tag(tag)

            # Match inside override tag clears highlight instead of misaligning.
            dialog.search_entry.set_text("i1")
            _pump()
            assert dialog.matches
            assert not window.editor_panel.text_buffer.get_iter_at_offset(0).has_tag(tag)
        finally:
            dialog.close()

        srt_tagged = "1\n00:00:01,000 --> 00:00:02,000\n<i>Hello</i> world\n"
        _open(window, tmp_path, "hl.srt", srt_tagged)
        _select(window, 0)
        window._on_replace(None, None)
        dialog = window._replace_dialog
        try:
            dialog.field_dropdown.set_selected(0)  # "visible"
            dialog.search_entry.set_text("world")
            _pump()
            tag = window.editor_panel._match_tag
            # In SRT raw buffer "<i>Hello</i> world", "world" is at offsets (13, 18).
            assert window.editor_panel.text_buffer.get_iter_at_offset(13).starts_tag(tag)
            assert window.editor_panel.text_buffer.get_iter_at_offset(18).ends_tag(tag)
        finally:
            dialog.close()

    def test_compatibility_and_batch_action_isolation(self, window, tmp_path):
        _open(window, tmp_path, "iso.ass", ASS_CONTENT)
        window.current_video_file = "/movies/example.mkv"
        window._update_document_actions()
        assert window.lookup_action("save").get_enabled() is True
        assert window.lookup_action("open").get_enabled() is True
        assert window.lookup_action("seek-nudge-forward").get_enabled() is True
        assert window.lookup_action("frame-step").get_enabled() is True

        # Entering Compatibility view disables editor/file/timeline actions.
        window._on_compat_toggle(window.compat_btn)
        assert window.content_stack.get_visible_child_name() == "compatibility"
        for name in ("save", "save-as", "open", "new", "add-entry",
                     "seek-nudge-forward", "frame-step", "seek-to-selection",
                     "play-pause", "go-to-time", "undo", "redo"):
            assert window.lookup_action(name).get_enabled() is False, name

        # Leaving Compatibility view restores editor actions.
        window._on_compat_toggle(window.compat_btn)
        assert window.content_stack.get_visible_child_name() == "main"
        assert window.lookup_action("save").get_enabled() is True
        assert window.lookup_action("seek-nudge-forward").get_enabled() is True

        # Entering Batch view disables editor timeline shortcuts while keeping go-to-time.
        window._navigate_to_batch()
        for name in ("seek-nudge-back", "seek-nudge-forward", "frame-step",
                     "frame-back-step", "seek-to-selection", "play-pause"):
            assert window.lookup_action(name).get_enabled() is False, name
        assert window.lookup_action("go-to-time").get_enabled() is True

        window.video_player.calls.clear()
        assert window._on_window_key_pressed(
            None, Gdk.keyval_from_name("Left"), 0, 0
        ) is False
        assert window._on_window_key_pressed(
            None, Gdk.keyval_from_name("space"), 0, 0
        ) is False
        assert window.video_player.calls == []
        window.current_video_file = None
        window._navigate_to_editor()

    def test_preferences_live_sync_preserves_player_conf_and_syncs_widgets(
        self, window, tmp_path, monkeypatch
    ):
        from gsub.preferences import AppPreferences, save_preferences
        from gsub.quality import QualitySettings

        base = AppPreferences(default_volume=0.8, subtitle_scale=1.0)
        # Simulate live player adjustments written to preferences.conf.
        conf_path = tmp_path / "conf_dir"
        conf_path.mkdir()
        monkeypatch.setattr(window, "_get_config_dir", lambda: str(conf_path))
        save_preferences(base, config_dir=str(conf_path))
        (conf_path / "preferences.conf").write_text(
            "\n".join([
                "player_volume=0.35",
                "player_muted=true",
                "waveform_enabled=true",
                "playback_speed=1.25",
                "cue_pre_roll_ms=200",
                "cue_post_roll_ms=300",
                "subtitle_scale=1.2",
            ]) + "\n",
            encoding="utf-8",
        )

        # Open PreferencesDialog via _on_preferences (prevent modal present).
        opened = []
        orig_prefs_cls = window_module.PreferencesDialog

        def capture_prefs(*args, **kwargs):
            dlg = orig_prefs_cls(*args, **kwargs)
            opened.append(dlg)
            return dlg

        monkeypatch.setattr(orig_prefs_cls, "present", lambda self, *a: None)
        monkeypatch.setattr(window_module, "PreferencesDialog", capture_prefs)
        window._on_preferences(None, None)
        assert len(opened) == 1
        assert opened[0].preferences.default_volume == pytest.approx(0.35)
        assert opened[0].preferences.player_muted is True
        assert opened[0].preferences.default_waveform_enabled is True
        assert opened[0].preferences.playback_speed == pytest.approx(1.25)
        assert opened[0].preferences.subtitle_scale == pytest.approx(1.2)

        # Also test _apply_preferences forwards all live settings including open QualityPanel.
        _open(window, tmp_path, "prefs_q.srt", SRT_CONTENT)
        window._on_quality_check(None, None)
        q_panel = window._quality_dialog
        recorded = []

        class FullPlayer(StubPlayer):
            def set_waveform_cache_max_mb(self, val):
                recorded.append(("cache", val))

            def set_volume(self, vol, muted=None):
                recorded.append(("volume", vol, muted))

            def set_waveform_enabled(self, enabled):
                recorded.append(("waveform", enabled))

            def set_subtitle_scale(self, scale):
                recorded.append(("scale", scale))

        orig_player = window.video_player
        window.video_player = FullPlayer()
        style_manager = Adw.StyleManager.get_default()
        try:
            updated = AppPreferences(
                color_scheme="dark",
                default_volume=0.45,
                player_muted=True,
                default_waveform_enabled=True,
                waveform_cache_max_mb=350,
                subtitle_scale=1.3,
                quality_settings=QualitySettings(max_cps=18.0),
            )
            window._apply_preferences(updated, sync_player_prefs=True)
            assert style_manager.get_color_scheme() == Adw.ColorScheme.FORCE_DARK
            assert ("cache", 350) in recorded
            assert ("volume", 0.45, True) in recorded
            assert ("waveform", True) in recorded
            assert ("scale", 1.3) in recorded
            assert q_panel.settings.max_cps == 18.0
        finally:
            style_manager.set_color_scheme(Adw.ColorScheme.DEFAULT)
            window.video_player = orig_player
            window._close_document_dialogs()

    def test_error_and_about_use_modern_adw_dialogs(self, window, monkeypatch):
        from gsub import __version__

        presented = []

        def record_present(dlg, parent=None):
            presented.append((dlg, parent))

        monkeypatch.setattr(Adw.AlertDialog, "present", record_present)
        monkeypatch.setattr(Adw.AboutDialog, "present", record_present)

        GsubWindow._show_error(window, "Something failed")
        assert len(presented) == 1
        err_dlg, err_parent = presented[0]
        assert isinstance(err_dlg, Adw.AlertDialog)
        assert err_parent is window
        assert err_dlg.get_heading() == "Something failed"
        assert err_dlg.get_default_response() == "ok"
        assert err_dlg.get_close_response() == "ok"

        window._on_about(None, None)
        assert len(presented) == 2
        about_dlg, about_parent = presented[1]
        assert isinstance(about_dlg, Adw.AboutDialog)
        assert about_parent is window
        assert about_dlg.get_application_name() == "Gsub"
        assert about_dlg.get_version() == __version__

    def test_clean_subtitle_html_preserves_br_as_newlines(self, window, tmp_path):
        srt_file = tmp_path / "br.srt"
        srt_file.write_text(
            "1\n00:00:01,000 --> 00:00:02,000\n<i>Line one</i><br/><b>Line two</b>\n",
            encoding="utf-8",
        )
        window._clean_subtitle_html(str(srt_file))
        cleaned = srt_file.read_text(encoding="utf-8")
        assert "Line one\nLine two" in cleaned


@pytest.mark.integration
class TestV09ReviewRegressions:
    """Regression tests for v0.9 Critical, High, Medium, and Low review fixes."""

    def test_reopen_with_encoding_picker_first_and_discard_failure_preserves_dirty_and_recovery(
        self, window, tmp_path, monkeypatch
    ):
        from gsub import save_workflow

        src = tmp_path / "arabic.srt"
        src.write_bytes("1\n00:00:01,000 --> 00:00:02,000\nمرحبا\n".encode("utf-8"))
        window._open_file_now(Gio.File.new_for_path(str(src)))
        _pump()
        doc = window.document
        doc.entries[0].text = "Unsaved precious edit"
        doc.modified = True
        window._mark_recovery_dirty()
        window._snapshot_recovery()
        assert window._recovery_store.load().editor.entries[0].text == "Unsaved precious edit"

        pickers = []
        orig_picker = window_module._EncodingPickerDialog

        class RecordingPicker(orig_picker):
            def present(self, parent=None):
                self.presented_parent = parent
                pickers.append(self)

        prompts = []

        class FakePrompt:
            def __init__(self, title, body):
                self.title = title
                self.body = body
                self.handlers = []
                prompts.append(self)

            def add_response(self, *_a):
                pass

            def set_response_appearance(self, *_a):
                pass

            def set_default_response(self, *_a):
                pass

            def set_close_response(self, *_a):
                pass

            def connect(self, _sig, handler):
                self.handlers.append(handler)

            def present(self, parent=None):
                self.parent = parent

            def respond(self, resp):
                for h in self.handlers:
                    h(self, resp)

        monkeypatch.setattr(window_module, "_EncodingPickerDialog", RecordingPicker)
        monkeypatch.setattr(save_workflow.Adw.AlertDialog, "new", FakePrompt)

        def unsaved_prompts():
            return [p for p in prompts if p.title == "Unsaved Changes"]

        try:
            # 1. Trigger Reopen with Encoding -> picker MUST open BEFORE Unsaved Changes prompt.
            window._on_reopen_encoding(None, None)
            assert len(pickers) == 1
            assert unsaved_prompts() == []
            assert pickers[0].presented_parent is window

            # Cancelling the picker leaves dirty state & recovery completely untouched.
            assert doc.modified is True
            assert window._recovery_store.load().editor.entries[0].text == "Unsaved precious edit"

            # 2. Confirming picker with an encoding that fails strict decode + Discard
            # must restore doc.modified = True and keep crash recovery intact!
            window._on_reopen_encoding(None, None)
            assert len(pickers) == 2
            pickers[1]._on_confirm("ascii")
            assert len(unsaved_prompts()) == 1
            unsaved_prompts()[-1].respond("discard")
            assert window.document is doc
            assert doc.modified is True
            assert window._recovery_store.load().editor.entries[0].text == "Unsaved precious edit"

            # 3. Confirming picker + Cancel keeps dirty state & recovery intact.
            pickers[1]._on_confirm("utf-8")
            assert len(unsaved_prompts()) == 2
            unsaved_prompts()[-1].respond("cancel")
            assert window.document is doc
            assert doc.modified is True
            assert window._recovery_store.load().editor.entries[0].text == "Unsaved precious edit"
        finally:
            window._save_guard_active = False
            doc.modified = False

    def test_batch_save_and_save_as_preserve_non_utf8_encodings(self, window, tmp_path):
        import codecs

        window.batch_file_list.clear()
        f_bom = tmp_path / "bom.srt"
        f_u16 = tmp_path / "u16.srt"
        f_cp = tmp_path / "ar.srt"
        f_bom.write_bytes(
            codecs.BOM_UTF8 + "1\n00:00:01,000 --> 00:00:02,000\nHello\n".encode("utf-8")
        )
        f_u16.write_bytes(
            codecs.BOM_UTF16_LE + "1\n00:00:01,000 --> 00:00:02,000\nWorld\n".encode("utf-16-le")
        )
        f_cp.write_bytes(
            "1\n00:00:01,000 --> 00:00:02,000\nمرحبا بالعالم\n".encode("cp1256")
        )

        window._add_batch_files([
            Gio.File.new_for_path(str(f_bom)),
            Gio.File.new_for_path(str(f_u16)),
            Gio.File.new_for_path(str(f_cp)),
        ])
        items = window.batch_file_list.get_all_files()
        assert len(items) == 3
        items[0].document.encoding = "utf-8-sig"
        items[1].document.encoding = "utf-16-le"
        items[2].document.encoding = "cp1256"
        items[0].document.entries[0].text = "Hello Edited"
        items[1].document.entries[0].text = "World Edited"
        items[2].document.entries[0].text = "مرحبا مجددا"
        for it in items:
            it.modified = it.document.modified = True

        # Save Selected in-place preserves encodings & BOMs.
        assert window._save_batch_items(items) is True
        assert f_bom.read_bytes().startswith(codecs.BOM_UTF8)
        assert f_u16.read_bytes().startswith(codecs.BOM_UTF16_LE)
        assert "مرحبا مجددا" in f_cp.read_bytes().decode("cp1256")

        # Save Selected As… also preserves encodings & BOMs.
        out_dir = tmp_path / "saved_as"
        out_dir.mkdir()
        target_paths = {
            id(items[0]): str(out_dir / "bom.srt"),
            id(items[1]): str(out_dir / "u16.srt"),
            id(items[2]): str(out_dir / "ar.srt"),
        }
        plan = window._batch_save_plan(items, target_paths=target_paths)
        window._write_batch_save_as_plan(plan, target_paths, str(out_dir))
        assert (out_dir / "bom.srt").read_bytes().startswith(codecs.BOM_UTF8)
        assert (out_dir / "u16.srt").read_bytes().startswith(codecs.BOM_UTF16_LE)
        assert "مرحبا مجددا" in (out_dir / "ar.srt").read_bytes().decode("cp1256")
        window.batch_file_list.clear()

    def test_restore_recovery_clears_raw_bytes_and_reopen_prefers_disk(
        self, window, tmp_path
    ):
        from gsub.parsers import SRTParser
        from gsub.recovery import RecoverySession

        file_a = tmp_path / "fileA.srt"
        file_b = tmp_path / "fileB.srt"
        file_a.write_text("1\n00:00:01,000 --> 00:00:02,000\nContent A\n", encoding="utf-8")
        file_b.write_text("1\n00:00:01,000 --> 00:00:02,000\nContent B\n", encoding="utf-8")

        window._open_file_now(Gio.File.new_for_path(str(file_a)))
        assert window._raw_file_bytes is not None
        assert b"Content A" in window._raw_file_bytes

        recovered_b = SRTParser.parse("1\n00:00:01,000 --> 00:00:02,000\nRecovered B\n")
        recovered_b.file_path = str(file_b)
        recovered_b.modified = True
        assert window._restore_recovery(RecoverySession(recovered_b, [])) is True
        assert window._raw_file_bytes is None
        assert window.current_file == str(file_b)

        # Reopen with encoding reads fileB from disk, NEVER stale fileA bytes!
        assert window._reopen_with_encoding("utf-8") is True
        assert window.document.entries[0].text == "Content B"

        # External edit on disk is picked up on reopen with encoding.
        file_b.write_text("1\n00:00:01,000 --> 00:00:02,000\nExternal Disk Edit\n", encoding="utf-8")
        assert window._reopen_with_encoding("utf-8") is True
        assert window.document.entries[0].text == "External Disk Edit"

    def test_restore_recovery_normalizes_batch_format_and_restores_raw_bytes_on_error(
        self, window, tmp_path, monkeypatch
    ):
        from gsub.parsers import ASSParser, SRTParser
        from gsub.recovery import RecoveredBatch, RecoverySession

        src = tmp_path / "orig.srt"
        src.write_text(SRT_CONTENT, encoding="utf-8")
        window._open_file_now(Gio.File.new_for_path(str(src)))
        orig_bytes = window._raw_file_bytes
        assert orig_bytes is not None

        # Simulate failure during _restore_recovery -> _raw_file_bytes must be rolled back.
        bad_doc = SRTParser.parse(SRT_CONTENT)
        monkeypatch.setattr(
            window.subtitle_list,
            "set_document",
            lambda _d: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        assert window._restore_recovery(RecoverySession(bad_doc, [])) is False
        assert window._raw_file_bytes is orig_bytes
        monkeypatch.undo()

        # Mixed ASS + SSA batch normalizes to ASS; mixed SRT + ASS normalizes to None.
        ass_doc = ASSParser.parse(ASS_CONTENT)
        ssa_doc = ASSParser.parse(ASS_CONTENT)
        ssa_doc.format = SubtitleFormat.SSA
        srt_doc = SRTParser.parse(SRT_CONTENT)
        assert window._restore_recovery(
            RecoverySession(
                None,
                [
                    RecoveredBatch(ass_doc, str(tmp_path / "1.ass")),
                    RecoveredBatch(ssa_doc, str(tmp_path / "2.ssa")),
                ],
            )
        )
        assert window.batch_format == SubtitleFormat.ASS
        assert window._restore_recovery(
            RecoverySession(
                None,
                [
                    RecoveredBatch(ass_doc, str(tmp_path / "1.ass")),
                    RecoveredBatch(srt_doc, str(tmp_path / "2.srt")),
                ],
            )
        )
        assert window.batch_format is None
        window.batch_file_list.clear()

    def test_single_compat_fix_refreshes_editor_uses_enumerate_and_handles_uppercase_fsp_and_none_style(
        self, window, tmp_path
    ):
        _open(window, tmp_path, "blur_refresh.ass", ASS_CONTENT)
        # Deliberately give entry.index != position + 1 to verify enumerate indexing.
        window.document.entries[0].index = 10
        window.document.entries[1].index = 20
        window._refresh_compat()
        _select(window, 0)
        assert "\\blur(99)" in window.editor_panel.tag_editor.get_block()

        blur_issue = next(i for i in window.compat_issues if i.fix and i.fix.get("kind") == "blur")
        window._apply_compat_fix(blur_issue)
        assert "\\blur(10)" in window.document.entries[0].text
        # EditorPanel tag_editor must be refreshed immediately.
        assert "\\blur(10)" in window.editor_panel.tag_editor.get_block()

        # Uppercase \FSP and style=None cue must be fixed by both single Fix and Fix All.
        fsp_ass = ASS_CONTENT.replace("Second line", "{\\FSP5}مرحبا")
        _open(window, tmp_path, "fsp_upper.ass", fsp_ass)
        spacing_issue = next(
            i for i in window.compat_issues if i.fix and i.fix.get("kind") == "spacing"
        )
        window._apply_compat_fix(spacing_issue)
        assert "\\FSP" not in window.document.entries[1].text
        assert "مرحبا" in window.document.entries[1].text

        # Now test style=None with Fix All and single Fix.
        _open(window, tmp_path, "fsp_none.ass", fsp_ass)
        window.document.entries[1].style = None
        window._refresh_compat()
        spacing_none = next(
            i for i in window.compat_issues if i.fix and i.fix.get("kind") == "spacing"
        )
        assert spacing_none.fix.get("style") is None
        window._apply_compat_fix(spacing_none)
        assert "\\FSP" not in window.document.entries[1].text

        _open(window, tmp_path, "fsp_none_all.ass", fsp_ass)
        window.document.entries[1].style = None
        window._refresh_compat()
        window._apply_all_compat_fixes()
        assert "\\FSP" not in window.document.entries[1].text

    def test_quality_panel_save_settings_preserves_live_player_conf(
        self, window, tmp_path, monkeypatch
    ):
        from gsub.preferences import AppPreferences, save_preferences

        conf_dir = tmp_path / "qpanel_conf"
        conf_dir.mkdir()
        monkeypatch.setattr(window, "_get_config_dir", lambda: str(conf_dir))
        window._preferences = AppPreferences(default_volume=0.8, subtitle_scale=1.0)
        save_preferences(window._preferences, config_dir=str(conf_dir))

        # Simulate live VideoPlayerWidget edits written directly to preferences.conf.
        (conf_dir / "preferences.conf").write_text(
            "player_volume=0.25\nplayer_muted=true\nwaveform_enabled=true\n"
            "playback_speed=1.5\nsubtitle_scale=1.25\n",
            encoding="utf-8",
        )

        _open(window, tmp_path, "qconf.srt", SRT_CONTENT)
        window._close_document_dialogs()
        window._on_quality_check(None, None)
        try:
            # Drive the real QualityPanel max_cps_row to trigger save_settings().
            window._quality_dialog.max_cps_row.set_value(19.0)
            conf_text = (conf_dir / "preferences.conf").read_text(encoding="utf-8")
            assert "player_volume=0.25" in conf_text
            assert "player_muted=true" in conf_text
            assert "waveform_enabled=true" in conf_text
            assert "playback_speed=1.5" in conf_text
            assert "subtitle_scale=1.25" in conf_text
            assert window._preferences.quality_settings.max_cps == 19.0
        finally:
            window._close_document_dialogs()

    def test_encoding_picker_shift_jis_unknown_and_markup_escaping(self, window):
        dlg = window_module._EncodingPickerDialog(
            window,
            title="Reopen & Decode <test>",
            subtitle="Choose encoding for Tom & Jerry <ep1>.srt",
            confirm_label="Reopen",
            include_auto=True,
            current_encoding="shift_jis",
        )
        assert dlg.encoding_row.get_selected_item().get_string() == "Shift-JIS"
        # Group title and description are markup-escaped.
        group = dlg.encoding_row.get_ancestor(Adw.PreferencesGroup)
        assert "&amp;" in group.get_title()
        assert "&lt;ep1&gt;" in group.get_description()

        # Unknown encoding is appended and preselected.
        dlg2 = window_module._EncodingPickerDialog(
            window,
            title="Reopen",
            subtitle="sub.srt",
            confirm_label="Reopen",
            include_auto=True,
            current_encoding="iso-8859-2",
        )
        assert dlg2.encoding_row.get_selected_item().get_string() == "iso-8859-2"

    def test_enforce_min_gap_uses_preferences_setting(self, window, tmp_path):
        from gsub.quality import QualitySettings

        tight_srt = (
            "1\n00:00:01,000 --> 00:00:02,000\nFirst\n\n"
            "2\n00:00:02,100 --> 00:00:03,000\nSecond\n"
        )
        _open(window, tmp_path, "gap.srt", tight_srt)
        orig_qs = window._preferences.quality_settings
        try:
            window._preferences.quality_settings = QualitySettings(min_gap_ms=200)
            window._on_enforce_min_gap(None, None)
            gap = (
                window.document.entries[1].start_time.total_milliseconds
                - window.document.entries[0].end_time.total_milliseconds
            )
            assert gap >= 200
        finally:
            window._preferences.quality_settings = orig_qs

    def test_recent_files_submenu_escapes_underscores_and_actions_update(
        self, window, tmp_path
    ):
        # 1. Underscores escaped as '__' in Recent Files submenu.
        f = tmp_path / "my_movie_ep01.srt"
        f.write_text(SRT_CONTENT, encoding="utf-8")
        window._open_file_now(Gio.File.new_for_path(str(f)))
        _pump()
        recent_menu = window._recent_menu
        files_sec = recent_menu.get_item_link(0, Gio.MENU_LINK_SECTION)
        labels = [
            files_sec.get_item_attribute_value(i, "label", None).get_string()
            for i in range(files_sec.get_n_items())
        ]
        assert "my__movie__ep01.srt" in labels

        # 2. scale-timing disabled on 0-entry doc; reopen-encoding enabled right after Save.
        _new_document(window)
        assert window.lookup_action("scale-timing").get_enabled() is False
        assert window.lookup_action("reopen-encoding").get_enabled() is False
        assert window.lookup_action("batch-add-files").get_enabled() is False

        window.activate_action("win.add-entry")
        assert window.lookup_action("scale-timing").get_enabled() is True

        saved_path = tmp_path / "newly_saved.srt"
        assert window._save_document(str(saved_path)) is True
        assert window.lookup_action("reopen-encoding").get_enabled() is True

        # Home screen header shows "Gsub" / "" even with open modified file.
        window.document.modified = True
        window._navigate_to_home()
        assert window.title_widget.get_title() == "Gsub"
        assert window.title_widget.get_subtitle() == ""
        window._navigate_to_editor()
        window.document.modified = False

    def test_extract_subtitle_skips_recent_and_last_dir_and_cleans_temp_on_cancel(
        self, window, tmp_path, monkeypatch
    ):
        from gsub import save_workflow
        from gsub.preferences import clear_recent_files, get_recent_files

        clear_recent_files(config_dir=window._get_config_dir())
        orig_dir = str(tmp_path)
        window._save_last_directory(orig_dir)

        extracted_paths = []

        def fake_extract(track_index, out_path, callback):
            extracted_paths.append(out_path)
            with open(out_path, "w", encoding="utf-8") as fh:
                fh.write(SRT_CONTENT)
            callback(True, None, "srt")

        window.video_player.subtitle_tracks = [
            {"id": 1, "index": 1, "title": "Eng", "language": "eng", "codec": "subrip"}
        ]
        monkeypatch.setattr(window.video_player, "subtitle_track_format", lambda _id: "srt")
        monkeypatch.setattr(window.video_player, "extract_subtitle_track", fake_extract)

        # Clean open -> loads extracted subtitle without polluting recent files or last_directory.
        _new_document(window)
        window.document.modified = False
        window._extract_and_load_subtitle_now(1)
        assert window.current_file is None
        assert window.lookup_action("reopen-encoding").get_enabled() is False
        assert window.last_directory == orig_dir
        assert not any(
            "subtitle_eng_" in item.get("path", "")
            for item in get_recent_files(config_dir=window._get_config_dir())
        )
        assert not Gio.File.new_for_path(extracted_paths[-1]).query_exists(None)

        # Dirty doc + cancel replacement -> temp file MUST be unlinked (no /tmp leak).
        window.document.modified = True
        prompts = []

        class FakePrompt:
            def __init__(self, *_a):
                self.handlers = []
                prompts.append(self)

            def add_response(self, *_a):
                pass

            def set_response_appearance(self, *_a):
                pass

            def set_default_response(self, *_a):
                pass

            def set_close_response(self, *_a):
                pass

            def connect(self, _sig, handler):
                self.handlers.append(handler)

            def present(self, *_a):
                pass

            def respond(self, resp):
                for h in self.handlers:
                    h(self, resp)

        monkeypatch.setattr(save_workflow.Adw.AlertDialog, "new", FakePrompt)
        try:
            window._extract_and_load_subtitle_now(1)
            assert len(prompts) == 1
            prompts[0].respond("cancel")
            assert not Gio.File.new_for_path(extracted_paths[-1]).query_exists(None)
        finally:
            window._save_guard_active = False
            window.document.modified = False

    def test_adw_dialogs_present_with_parent_and_hidden_quality_panel_not_refreshed(
        self, window, tmp_path, monkeypatch
    ):
        _open(window, tmp_path, "dialogs.ass", ASS_CONTENT)
        presented_with = []

        for attr_name in (
            "TimeShiftDialog",
            "ASSInfoDialog",
            "ASSStylesDialog",
            "BulkApplyStyleDialog",
            "BatchStylePropsDialog",
            "BatchConfirmDialog",
            "TrackSelectionDialog",
        ):
            def _make_stub(name):
                class _Stub:
                    def __init__(self, *args, **kwargs):
                        pass

                    def connect(self, *_a):
                        pass

                    def present(self, parent=None):
                        presented_with.append((name, parent))
                return _Stub

            monkeypatch.setattr(window_module, attr_name, _make_stub(attr_name))

        window._on_time_shift(None, None)
        window._on_ass_info_styles(None, None)
        window._on_ass_styles(None, None)
        window._on_bulk_apply_style(None, None)
        window._on_batch_style_props(None, None)
        window._show_track_selection_dialog()

        # Also test BatchConfirmDialog.present(self)
        window.batch_file_list.clear()
        f = tmp_path / "b.srt"
        f.write_text(SRT_CONTENT, encoding="utf-8")
        window._add_batch_files([Gio.File.new_for_path(str(f))])
        window.batch_operations.offset_row.set_value(100)
        window._on_batch_apply()
        window.batch_file_list.clear()
        window.batch_operations.reset()

        assert len(presented_with) == 7
        assert all(parent is window for _name, parent in presented_with)

        # Hidden QualityPanel is NOT refreshed on _document_mutated(); visible one IS.
        window._close_document_dialogs()
        window._on_quality_check(None, None)
        refreshes = []
        monkeypatch.setattr(window._quality_dialog, "refresh", lambda: refreshes.append(True))
        window._document_mutated()
        assert len(refreshes) == 1
        window._show_subtitle_list()
        window._document_mutated()
        assert len(refreshes) == 1
        window._close_document_dialogs()

    def test_non_local_gio_file_guards_and_unsupported_batch_toast_and_paired_drop_cancel(
        self, window, tmp_path, monkeypatch
    ):
        from types import SimpleNamespace
        from gsub import save_workflow

        # 1. Non-local Gio.File (get_path() -> None) in _open_file_now & _on_batch_save_dir_selected
        window.errors.clear()
        remote = SimpleNamespace(get_path=lambda: None)
        assert window._open_file_now(remote) is False
        assert any("no local file path" in e for e in window.errors)

        window.errors.clear()
        folder_dialog = SimpleNamespace(select_folder_finish=lambda _r: remote)
        window._on_batch_save_dir_selected(folder_dialog, None, [])
        assert any("no local file path" in e for e in window.errors)

        # 2. Unsupported file in _add_batch_files shows a toast instead of silent skip.
        window.batch_file_list.clear()
        window.toasts.clear()
        txt = tmp_path / "readme.txt"
        txt.write_text("not a subtitle", encoding="utf-8")
        added = window._add_batch_files([Gio.File.new_for_path(str(txt))])
        assert added == 0
        assert any("readme.txt" in t and "unsupported" in t.lower() for t in window.toasts)

        # 3. Paired drop (video + subtitle) does not load video if user cancels dirty prompt.
        _open(window, tmp_path, "dirty.srt", SRT_CONTENT)
        window.document.modified = True
        opened_videos = []
        monkeypatch.setattr(window, "open_video", opened_videos.append)

        prompts = []

        class FakePrompt:
            def __init__(self, *_a):
                self.handlers = []
                prompts.append(self)

            def add_response(self, *_a):
                pass

            def set_response_appearance(self, *_a):
                pass

            def set_default_response(self, *_a):
                pass

            def set_close_response(self, *_a):
                pass

            def connect(self, _sig, handler):
                self.handlers.append(handler)

            def present(self, *_a):
                pass

            def respond(self, resp):
                for h in self.handlers:
                    h(self, resp)

        monkeypatch.setattr(save_workflow.Adw.AlertDialog, "new", FakePrompt)
        sub_gfile = Gio.File.new_for_path(str(tmp_path / "new.srt"))
        (tmp_path / "new.srt").write_text(SRT_CONTENT, encoding="utf-8")
        vid_gfile = Gio.File.new_for_path(str(tmp_path / "clip.mp4"))
        monkeypatch.setattr(
            window,
            "_is_video_file",
            lambda gf: gf is vid_gfile,
        )
        drop_val = SimpleNamespace(get_files=lambda: [sub_gfile, vid_gfile])
        try:
            window._on_home_files_drop(None, drop_val, 0, 0)
            assert opened_videos == []
            assert len(prompts) == 1
            prompts[-1].respond("cancel")
            assert opened_videos == []
        finally:
            window._save_guard_active = False
            window.document.modified = False

    def test_multi_cue_metadata_and_margin_handlers_preserve_none_fields(
        self, window, tmp_path
    ):
        _open(window, tmp_path, "multi.ass", ASS_CONTENT)
        window.document.entries[0].layer = 1
        window.document.entries[0].actor = "Alice"
        window.document.entries[0].effect = "Fade"
        window.document.entries[0].margin_l = 10
        window.document.entries[0].margin_r = 20
        window.document.entries[0].margin_v = 30
        window.document.entries[1].layer = 5
        window.document.entries[1].actor = "Bob"
        window.document.entries[1].effect = "Scroll"
        window.document.entries[1].margin_l = 40
        window.document.entries[1].margin_r = 50
        window.document.entries[1].margin_v = 60

        # Change ONLY layer -> actor and effect stay distinct per entry!
        window._on_multi_metadata_changed(None, [0, 1], 9, None, None)
        assert window.document.entries[0].layer == 9
        assert window.document.entries[1].layer == 9
        assert window.document.entries[0].actor == "Alice"
        assert window.document.entries[1].actor == "Bob"
        assert window.document.entries[0].effect == "Fade"
        assert window.document.entries[1].effect == "Scroll"

        # Change ONLY margin_r -> margin_l and margin_v stay distinct per entry!
        window._on_multi_position_changed(None, [0, 1], None, 77, None)
        assert window.document.entries[0].margin_l == 10
        assert window.document.entries[0].margin_r == 77
        assert window.document.entries[0].margin_v == 30
        assert window.document.entries[1].margin_l == 40
        assert window.document.entries[1].margin_r == 77
        assert window.document.entries[1].margin_v == 60

    def test_rebalance_text_uses_preferences_max_lines(self, window, tmp_path):
        from dataclasses import replace

        text = (
            "Alpha bravo charlie delta echo foxtrot golf hotel india juliet "
            "kilo lima mike november oscar papa"
        )
        _open(window, tmp_path, "rebalance_max_lines.srt", SRT_CONTENT.replace("First subtitle", text))
        _select(window, 0)

        orig_qs = window._preferences.quality_settings
        try:
            # With max_lines=3 and max_chars_per_line=35, reflow produces 3 balanced lines.
            window._preferences.quality_settings = replace(
                orig_qs, max_chars_per_line=35, max_lines=3
            )
            window._on_rebalance_text(None, None)
            lines_three = window.document.entries[0].text.splitlines()
            assert len(lines_three) == 3

            # With max_lines=1, reflow collapses multi-line text onto a single line.
            window._preferences.quality_settings = replace(
                orig_qs, max_chars_per_line=35, max_lines=1
            )
            window._on_rebalance_text(None, None)
            lines_one = window.document.entries[0].text.splitlines()
            assert len(lines_one) == 1
        finally:
            window._preferences.quality_settings = orig_qs

    def test_editor_panel_multi_cue_single_field_edit_preserves_untouched_fields(
        self, window, tmp_path
    ):
        _open(window, tmp_path, "multi_panel.ass", ASS_CONTENT)
        e0, e1 = window.document.entries[0], window.document.entries[1]
        e0.layer, e0.actor, e0.effect = 1, "Alice", "Fade"
        e0.margin_l, e0.margin_r, e0.margin_v = 10, 20, 30
        e1.layer, e1.actor, e1.effect = 5, "Bob", "Scroll"
        e1.margin_l, e1.margin_r, e1.margin_v = 40, 50, 60

        # Select both cues through the real SubtitleListView -> window -> EditorPanel wiring.
        window.subtitle_list.select_entry(0, clear_others=True)
        window.subtitle_list.select_entry(1, clear_others=False)
        _pump()
        assert window.subtitle_list.get_selected_positions() == [0, 1]

        # Edit ONLY layer via EditorPanel -> flush -> window._on_multi_metadata_changed.
        window.editor_panel.layer_spin.set_value(9)
        window.editor_panel.flush_pending_changes()
        assert e0.layer == 9 and e1.layer == 9
        assert e0.actor == "Alice" and e1.actor == "Bob"
        assert e0.effect == "Fade" and e1.effect == "Scroll"

        # Edit ONLY actor via EditorPanel -> flush -> preserves layer and distinct effects.
        window.editor_panel.actor_row.set_text("Narrator")
        window.editor_panel.flush_pending_changes()
        assert e0.layer == 9 and e1.layer == 9
        assert e0.actor == "Narrator" and e1.actor == "Narrator"
        assert e0.effect == "Fade" and e1.effect == "Scroll"

        # Edit ONLY margin_r via EditorPanel -> flush -> window._on_multi_position_changed.
        window.editor_panel.margin_r_spin.set_value(77)
        window.editor_panel.flush_pending_changes()
        assert (e0.margin_l, e0.margin_r, e0.margin_v) == (10, 77, 30)
        assert (e1.margin_l, e1.margin_r, e1.margin_v) == (40, 77, 60)

    def test_low_polish_srt_cue_style_none_autosave_queue_and_batch_replace_action(
        self, window, tmp_path
    ):
        # _create_cue_with_range leaves style=None on SRT/VTT.
        _open(window, tmp_path, "cue_style.srt", SRT_CONTENT)
        window._create_cue_with_range(9000, 11000)
        assert window.document.entries[-1].style is None

        # _queue_recovery respects autosave_recovery_enabled=False.
        orig_enabled = window._preferences.autosave_recovery_enabled
        try:
            window._preferences.autosave_recovery_enabled = False
            window._update_recovery_timer()
            window._queue_recovery()
            assert window._recovery_debounce_id is None
        finally:
            window._preferences.autosave_recovery_enabled = orig_enabled

        # Batch win.replace follows get_selected_files().
        window.batch_file_list.clear()
        f = tmp_path / "rep.srt"
        f.write_text(SRT_CONTENT, encoding="utf-8")
        window._add_batch_files([Gio.File.new_for_path(str(f))])
        window._navigate_to_batch()
        item = window.batch_file_list.get_all_files()[0]
        item.selected = True
        window._update_document_actions()
        assert window.lookup_action("replace").get_enabled() is True
        item.selected = False
        window._update_document_actions()
        assert window.lookup_action("replace").get_enabled() is False
        window.batch_file_list.clear()
        window._navigate_to_editor()


class TestRecentMenuWidthAndTruncation:
    """Long filenames in Recent Files must not inflate the Editor main menu."""

    def test_format_recent_menu_label_preserves_short_and_middle_truncates_long(self):
        fmt = window_module._format_recent_menu_label
        width = window_module._display_width

        # Short filenames stay completely untouched.
        assert fmt("/tmp/my_movie_ep01.srt") == "my_movie_ep01.srt"
        assert fmt("/tmp/sample.ass") == "sample.ass"

        # Long Latin filename preserves extension and stays within display width.
        long_latin = (
            "/videos/[SubsPlease] Really Long Anime Series Title Season 2 - 12 "
            "(1080p) [A1B2C3D4].ass"
        )
        truncated = fmt(long_latin, max_width=36)
        assert truncated.endswith(".ass")
        assert "…" in truncated
        assert width(truncated) <= 36

        # Wide CJK filenames count 2 columns per character.
        long_cjk = "/videos/" + "日本語字幕ファイル名テスト" * 4 + ".srt"
        truncated_cjk = fmt(long_cjk, max_width=36)
        assert truncated_cjk.endswith(".srt")
        assert "…" in truncated_cjk
        assert width(truncated_cjk) <= 36

        # Extensionless long filename still truncates cleanly.
        no_ext = "/tmp/" + "x" * 80
        truncated_no_ext = fmt(no_ext, max_width=36)
        assert "…" in truncated_no_ext
        assert width(truncated_no_ext) <= 36

    def test_take_suffix_width_and_label_never_leave_orphaned_combining_marks(self):
        import unicodedata

        take_suffix = window_module._take_suffix_width
        fmt = window_module._format_recent_menu_label

        # Directly slicing NFD decomposed characters must drop orphaned leading marks.
        assert take_suffix("e\u0301x", 1) == "x"
        assert take_suffix("a\u0301\u0327b", 1) == "b"
        assert take_suffix("e\u0301x", 2) == "e\u0301x"
        assert take_suffix("\u0301", 1) == ""

        # Middle-truncating a long NFD filename across various budgets never leaves
        # a combining mark immediately after the ellipsis.
        nfd_name = "/tmp/" + ("Cafe\u0301_Re\u0301sume\u0301_" * 5) + "ep01.srt"
        for max_w in range(10, 38):
            truncated = fmt(nfd_name, max_width=max_w)
            assert "…" in truncated
            after = truncated.split("…", 1)[1]
            if after:
                assert unicodedata.combining(after[0]) == 0, (
                    f"Orphaned combining mark after ellipsis for max_width={max_w}: {truncated!r}"
                )

    def test_editor_popover_menu_width_stays_bounded_with_long_recent_filename(
        self, window, tmp_path
    ):
        from gsub.preferences import clear_recent_files

        clear_recent_files(config_dir=window._get_config_dir())
        window._refresh_recent_files()
        long_name = (
            "[SubsPlease] Extremely Long Subtitle Release Title Season 3 Episode 24 "
            "(1080p BluRay x265 10bit) [DEADBEEF1234].srt"
        )
        path = tmp_path / long_name
        path.write_text(SRT_CONTENT, encoding="utf-8")

        window.present()
        window._open_file_now(Gio.File.new_for_path(str(path)))
        _pump()

        window.menu_button.popup()
        for _ in range(20):
            GLib.MainContext.default().iteration(False)
        pop = window.menu_button.get_popover()
        content = pop.get_first_child()
        _min_w, nat_w, _, _ = content.measure(Gtk.Orientation.HORIZONTAL, -1)
        alloc_w = pop.get_width()
        window.menu_button.popdown()
        _pump()
        clear_recent_files(config_dir=window._get_config_dir())
        window._refresh_recent_files()

        # Previously a ~115-char filename inflated nat_w past 800px; bounded now.
        assert nat_w < 380, f"PopoverMenu content natural width too wide: {nat_w}"
        assert alloc_w < 420, f"PopoverMenu allocated width too wide: {alloc_w}"


@pytest.mark.integration
class TestCaptureTransportAndFocusGuards:
    """Capture-phase Space/seek/scale handling and modal/popover/editable guards."""

    def test_menu_buttons_disable_focus_on_click_but_remain_focusable(self, window):
        for btn in (
            window.menu_button,
            window.styles_button,
            window.tools_button,
            window.new_fmt_button,
        ):
            assert btn.get_focus_on_click() is False
            child = btn.get_first_child()
            assert child is not None
            assert child.get_focus_on_click() is False
            assert child.get_focusable() is True

    def test_capture_space_and_arrows_work_on_menubutton_button_and_listview(
        self, window, tmp_path
    ):
        _open(window, tmp_path, "cap.srt", SRT_CONTENT)
        _select(window, 0)
        window.present()
        window.current_video_file = "/movies/example.mkv"
        window._update_document_actions()
        _pump()

        shift = int(Gdk.ModifierType.SHIFT_MASK)
        targets = (
            window.menu_button.get_first_child(),
            window.save_button,
            window.subtitle_list.list_view,
        )
        try:
            for widget in targets:
                widget.grab_focus()
                _pump()
                window.video_player.calls.clear()

                assert window._on_window_key_capture(
                    None, Gdk.KEY_space, 0, 0
                ) is True
                assert window._on_window_key_capture(
                    None, Gdk.KEY_KP_Space, 0, 0
                ) is True
                assert window._on_window_key_capture(
                    None, Gdk.KEY_Right, 0, 0
                ) is True
                assert window._on_window_key_capture(
                    None, Gdk.KEY_KP_Left, 0, shift
                ) is True
                assert window._on_window_key_capture(
                    None, Gdk.KEY_period, 0, 0
                ) is True
                assert window._on_window_key_capture(
                    None, Gdk.KEY_comma, 0, 0
                ) is True
                assert len(window.video_player.named("toggle_play_pause")) == 2
                assert len(window.video_player.named("seek")) == 2
                assert window.video_player.named("frame_step") == [False, True]
        finally:
            window.current_video_file = None
            window._update_document_actions()

    def test_capture_yields_to_all_text_editable_widgets(self, window, tmp_path):
        _open(window, tmp_path, "edit_focus.ass", ASS_CONTENT)
        _select(window, 0)
        window.present()
        window.current_video_file = "/movies/example.mkv"
        window._update_document_actions()
        window.subtitle_list.set_search_visible(True)
        _pump()

        editable_widgets = (
            window.editor_panel.text_view,
            window.editor_panel.actor_row,
            window.editor_panel.start_hour,
            window.editor_panel.layer_spin,
            window.subtitle_list.search_entry,
        )
        try:
            for widget in editable_widgets:
                widget.grab_focus()
                _pump()
                focus = window.get_focus()
                assert window_module._is_editable_focus(focus) is True, (
                    f"{type(widget).__name__} focus {type(focus).__name__} should be editable"
                )
                window.video_player.calls.clear()
                for kv in (
                    Gdk.KEY_space,
                    Gdk.KEY_Left,
                    Gdk.KEY_Right,
                    Gdk.KEY_period,
                    Gdk.KEY_comma,
                    Gdk.KEY_plus,
                    Gdk.KEY_0,
                ):
                    assert window._on_window_key_capture(None, kv, 0, 0) is False
                assert window._on_window_key_pressed(
                    None, Gdk.KEY_Delete, 0, 0
                ) is False
                assert window.video_player.calls == []
        finally:
            window.subtitle_list.set_search_visible(False)
            window.current_video_file = None
            window._update_document_actions()

    def test_capture_yields_without_video_and_on_non_editor_views(self, window, tmp_path):
        _open(window, tmp_path, "novid.srt", SRT_CONTENT)
        _select(window, 0)
        window.present()
        window.save_button.grab_focus()
        _pump()

        # Without a video loaded, CAPTURE yields so focused buttons can still use Space.
        window.current_video_file = None
        window._update_document_actions()
        assert window._on_window_key_capture(None, Gdk.KEY_space, 0, 0) is False

        # With a video loaded, Home/Batch/Compatibility views must not hijack Space.
        window.current_video_file = "/movies/example.mkv"
        window._update_document_actions()
        try:
            window._navigate_to_home()
            assert window._on_window_key_capture(None, Gdk.KEY_space, 0, 0) is False
            window._navigate_to_batch()
            assert window._on_window_key_capture(None, Gdk.KEY_space, 0, 0) is False
            window._navigate_to_editor()
            window._on_compat_toggle(window.compat_btn)
            assert window._on_window_key_capture(None, Gdk.KEY_space, 0, 0) is False
            window._on_compat_toggle(window.compat_btn)
        finally:
            window.current_video_file = None
            window._navigate_to_editor()
            window._update_document_actions()

    def test_capture_and_bubble_yield_to_open_popover_and_adw_dialog(
        self, window, tmp_path
    ):
        _open(window, tmp_path, "modal.srt", SRT_CONTENT)
        _select(window, 0)
        window.present()
        window.current_video_file = "/movies/example.mkv"
        # Push one edit so undo is enabled before presenting the dialog.
        window._on_text_changed(None, 0, "Edited line")
        window._update_document_actions()
        window._update_undo_redo_buttons()
        assert window.lookup_action("undo").get_enabled() is True
        assert window.lookup_action("remove-entry").get_enabled() is True

        # 1. Open main menu popover -> capture & bubble yield.
        window.menu_button.popup()
        _pump()
        try:
            assert window._has_open_dialog_or_popover() is True
            assert window._on_window_key_capture(None, Gdk.KEY_space, 0, 0) is False
            assert window._on_window_key_pressed(None, Gdk.KEY_Delete, 0, 0) is False
        finally:
            window.menu_button.popdown()
            _pump()

        # 2. Open Adw.Dialog -> capture, bubble Delete, and win.* actions are blocked.
        dlg = Adw.Dialog(title="Modal Check")
        dlg_btn = Gtk.Button(label="Inside")
        dlg.set_child(dlg_btn)
        dlg.present(window)
        for _ in range(15):
            GLib.MainContext.default().iteration(False)
        try:
            assert window.get_visible_dialog() is dlg
            assert window._on_window_key_capture(None, Gdk.KEY_space, 0, 0) is False
            assert window._on_window_key_pressed(None, Gdk.KEY_Delete, 0, 0) is False
            assert window.lookup_action("undo").get_enabled() is False
            assert window.lookup_action("duplicate-entry").get_enabled() is False
            assert window.lookup_action("save").get_enabled() is False
            assert len(window.document.entries) == 3
        finally:
            dlg.force_close()
            for _ in range(15):
                GLib.MainContext.default().iteration(False)
            window.current_video_file = None
            window._update_document_actions()
            window._update_undo_redo_buttons()

        # Closing the dialog restores actions cleanly.
        assert window.get_visible_dialog() is None
        assert window.lookup_action("undo").get_enabled() is True
        assert window.lookup_action("remove-entry").get_enabled() is True

    def test_capture_yields_arrows_to_scale_but_keeps_space(self, window, tmp_path, monkeypatch):
        _open(window, tmp_path, "scale.srt", SRT_CONTENT)
        window.current_video_file = "/movies/example.mkv"
        window._update_document_actions()
        scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL)
        monkeypatch.setattr(window, "get_focus", lambda: scale)
        window.video_player.calls.clear()
        try:
            assert window._on_window_key_capture(None, Gdk.KEY_Left, 0, 0) is False
            assert window._on_window_key_capture(None, Gdk.KEY_Right, 0, 0) is False
            assert window._on_window_key_capture(None, Gdk.KEY_plus, 0, 0) is False
            assert window._on_window_key_capture(None, Gdk.KEY_space, 0, 0) is True
            assert window.video_player.named("toggle_play_pause") == [()]
        finally:
            window.current_video_file = None
            window._update_document_actions()

    def test_capture_dispatches_subtitle_scale_keys_from_editor(
        self, window, tmp_path, monkeypatch
    ):
        _open(window, tmp_path, "zoom.srt", SRT_CONTENT)
        _select(window, 0)
        window.present()
        window.subtitle_list.list_view.grab_focus()
        window.current_video_file = "/movies/example.mkv"
        window._update_document_actions()
        _pump()

        handled_calls = []

        def fake_scale(keyval, state):
            if keyval in (Gdk.KEY_plus, Gdk.KEY_equal, Gdk.KEY_minus, Gdk.KEY_0):
                mods = int(state) & int(Gtk.accelerator_get_default_mod_mask())
                if mods == 0 or (keyval == Gdk.KEY_plus and mods == int(Gdk.ModifierType.SHIFT_MASK)):
                    handled_calls.append((keyval, state))
                    return True
            return False

        monkeypatch.setattr(
            window.video_player, "handle_subtitle_scale_key", fake_scale, raising=False
        )
        try:
            assert window._on_window_key_capture(
                None, Gdk.KEY_plus, 0, int(Gdk.ModifierType.SHIFT_MASK)
            ) is True
            assert window._on_window_key_capture(None, Gdk.KEY_minus, 0, 0) is True
            assert window._on_window_key_capture(None, Gdk.KEY_0, 0, 0) is True
            assert window._on_window_key_capture(
                None, Gdk.KEY_0, 0, int(Gdk.ModifierType.CONTROL_MASK)
            ) is False
            assert len(handled_calls) == 3
        finally:
            window.current_video_file = None
            window._update_document_actions()

    def test_batch_view_window_delete_fallback_and_modifier_guard(
        self, window, tmp_path, monkeypatch
    ):
        window.batch_file_list.clear()
        f1 = tmp_path / "b1.srt"
        f2 = tmp_path / "b2.srt"
        f1.write_text(SRT_CONTENT, encoding="utf-8")
        f2.write_text(SRT_CONTENT, encoding="utf-8")
        window._add_batch_files([
            Gio.File.new_for_path(str(f1)),
            Gio.File.new_for_path(str(f2)),
        ])
        window._navigate_to_batch()
        window.present()
        # Focus outside BatchFileList.list_view (e.g. a non-editable header button).
        window.batch_add_button.grab_focus()
        _pump()

        try:
            # Alt+Delete must be ignored.
            assert window._on_window_key_pressed(
                None, Gdk.KEY_Delete, 0, int(Gdk.ModifierType.ALT_MASK)
            ) is False
            assert window.batch_file_list.file_count == 2

            # Plain KP_Delete removes selected file.
            assert window._on_window_key_pressed(None, Gdk.KEY_KP_Delete, 0, 0) is True
            assert window.batch_file_list.file_count == 1

            # Editable focus in BatchOperationsPanel must NOT remove batch files.
            monkeypatch.setattr(window, "get_focus", lambda: Gtk.Entry())
            assert window._on_window_key_pressed(None, Gdk.KEY_Delete, 0, 0) is False
            assert window.batch_file_list.file_count == 1
            monkeypatch.undo()

            # Ctrl+Shift+Delete clears remaining batch files.
            ctrl_shift = int(
                Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK
            )
            assert window._on_window_key_pressed(
                None, Gdk.KEY_Delete, 0, ctrl_shift
            ) is True
            assert window.batch_file_list.file_count == 0
        finally:
            window.batch_file_list.clear()
            window._navigate_to_editor()

    def test_batch_integration_hooks_called_when_present(self, window, tmp_path, monkeypatch):
        res_calls = []
        flush_calls = []
        monkeypatch.setattr(
            window.batch_operations,
            "set_resolution_defaults",
            lambda w, h: res_calls.append((w, h)),
        )
        monkeypatch.setattr(
            window.batch_operations,
            "flush_pending_edits",
            lambda: flush_calls.append(True),
        )
        window.batch_file_list.clear()
        f = tmp_path / "hook.ass"
        f.write_text(ASS_CONTENT, encoding="utf-8")
        window._add_batch_files([Gio.File.new_for_path(str(f))])
        assert res_calls

        # Live typing into offset_row enables Apply… immediately.
        window.batch_operations.reset()
        window._update_batch_action_buttons()
        assert window.batch_apply_btn.get_sensitive() is False
        window.batch_operations.offset_row.set_text("500")
        assert window.batch_apply_btn.get_sensitive() is True

        window._on_batch_apply()
        assert flush_calls
        if (dlg := window.get_visible_dialog()) is not None:
            dlg.force_close()
            for _ in range(15):
                GLib.MainContext.default().iteration(False)
        window.batch_operations.reset()
        window.batch_file_list.clear()
        window._navigate_to_editor()

    def test_apply_preferences_forwards_spellcheck_settings(self, window, monkeypatch):
        from gsub.preferences import AppPreferences

        calls = []
        orig = window.editor_panel.set_spellcheck_settings

        def spy(*, enabled, language="auto", config_dir=None, checker=None):
            calls.append((enabled, language, config_dir))
            return orig(
                enabled=enabled,
                language=language,
                config_dir=config_dir,
                checker=checker,
            )

        monkeypatch.setattr(window.editor_panel, "set_spellcheck_settings", spy)
        try:
            window._apply_preferences(
                AppPreferences(spellcheck_enabled=False, spellcheck_language="en_GB"),
                sync_player_prefs=False,
            )
            assert calls[-1] == (False, "en_GB", window._get_config_dir())
            assert window.editor_panel._spellcheck_enabled is False

            window._apply_preferences(
                AppPreferences(spellcheck_enabled=True, spellcheck_language="auto"),
                sync_player_prefs=False,
            )
            assert calls[-1] == (True, "auto", window._get_config_dir())
            assert window.editor_panel._spellcheck_enabled is True
        finally:
            monkeypatch.undo()
            window._apply_preferences(AppPreferences(), sync_player_prefs=False)

    def test_rtl_bidi_transform_menu_gating_and_undo_redo(self, window, tmp_path):
        bidi_actions = (
            "fix-rtl-punctuation",
            "wrap-rtl",
            "wrap-ltr",
            "strip-bidi",
        )

        # 1. Verify Transform Text submenu exposes the titled "RTL / BiDi" section.
        tools_menu = window.tools_button.get_menu_model()
        assert tools_menu is not None

        def find_submenu(menu, target_label):
            for i in range(menu.get_n_items()):
                label = menu.get_item_attribute_value(
                    i, Gio.MENU_ATTRIBUTE_LABEL, None
                )
                sub = menu.get_item_link(i, Gio.MENU_LINK_SUBMENU)
                if sub is not None:
                    if label is not None and label.get_string() == target_label:
                        return sub
                    nested = find_submenu(sub, target_label)
                    if nested is not None:
                        return nested
                sec = menu.get_item_link(i, Gio.MENU_LINK_SECTION)
                if sec is not None:
                    nested = find_submenu(sec, target_label)
                    if nested is not None:
                        return nested
            return None

        transform_menu = find_submenu(tools_menu, "Transform Text")
        assert transform_menu is not None

        bidi_section = None
        for i in range(transform_menu.get_n_items()):
            lbl = transform_menu.get_item_attribute_value(
                i, Gio.MENU_ATTRIBUTE_LABEL, None
            )
            sec = transform_menu.get_item_link(i, Gio.MENU_LINK_SECTION)
            if sec is not None and lbl is not None and lbl.get_string() == "RTL / BiDi":
                bidi_section = sec
                break
        assert bidi_section is not None

        menu_items = []
        for i in range(bidi_section.get_n_items()):
            lbl = bidi_section.get_item_attribute_value(
                i, Gio.MENU_ATTRIBUTE_LABEL, None
            ).get_string()
            act = bidi_section.get_item_attribute_value(
                i, Gio.MENU_ATTRIBUTE_ACTION, None
            ).get_string()
            menu_items.append((lbl, act))
        assert menu_items == [
            ("Fix RTL Punctuation", "win.fix-rtl-punctuation"),
            ("Wrap as RTL", "win.wrap-rtl"),
            ("Wrap as LTR", "win.wrap-ltr"),
            ("Strip BiDi Controls", "win.strip-bidi"),
        ]

        # 2. Sensitivity gating across empty doc, populated Editor, Home, Batch,
        #    Compatibility, and open Adw.Dialog.
        window._create_new_document(SubtitleFormat.SRT)
        assert len(window.document.entries) == 0
        for name in bidi_actions:
            assert window.lookup_action(name).get_enabled() is False

        rtl_srt = (
            "1\n00:00:01,000 --> 00:00:03,000\n<i>.مرحبا</i>\n\n"
            "2\n00:00:04,000 --> 00:00:06,000\nHello world\n"
        )
        _open(window, tmp_path, "bidi.srt", rtl_srt)
        for name in bidi_actions:
            assert window.lookup_action(name).get_enabled() is True

        window._navigate_to_home()
        for name in bidi_actions:
            assert window.lookup_action(name).get_enabled() is False

        window._navigate_to_batch()
        for name in bidi_actions:
            assert window.lookup_action(name).get_enabled() is False

        window._navigate_to_editor()
        window._on_compat_toggle(window.compat_btn)
        for name in bidi_actions:
            assert window.lookup_action(name).get_enabled() is False
        window._on_compat_toggle(window.compat_btn)
        for name in bidi_actions:
            assert window.lookup_action(name).get_enabled() is True

        dlg = Adw.Dialog(title="Blocking Dialog")
        dlg.set_child(Gtk.Box())
        window.present()
        dlg.present(window)
        for _ in range(15):
            GLib.MainContext.default().iteration(False)
        try:
            assert window.get_visible_dialog() is dlg
            for name in bidi_actions:
                assert window.lookup_action(name).get_enabled() is False
        finally:
            dlg.force_close()
            for _ in range(15):
                GLib.MainContext.default().iteration(False)
        assert window.get_visible_dialog() is None
        for name in bidi_actions:
            assert window.lookup_action(name).get_enabled() is True

        # 3. Execute all 4 RTL/BiDi transforms via actions + verify Undo/Redo.
        _select(window, 0)
        window.activate_action("win.fix-rtl-punctuation", None)
        fixed = window.document.entries[0].text
        assert fixed == "<i>مرحبا.\u200f</i>"
        assert window.document.entries[1].text == "Hello world"

        window._on_undo(None, None)
        assert window.document.entries[0].text == "<i>.مرحبا</i>"
        window._on_redo(None, None)
        assert window.document.entries[0].text == fixed

        window.activate_action("win.wrap-rtl", None)
        wrapped_rtl = window.document.entries[0].text
        assert wrapped_rtl == "<i>\u202bمرحبا.\u200f\u202c</i>"
        window._on_undo(None, None)
        assert window.document.entries[0].text == fixed
        window._on_redo(None, None)
        assert window.document.entries[0].text == wrapped_rtl

        window.activate_action("win.wrap-ltr", None)
        wrapped_ltr = window.document.entries[0].text
        assert wrapped_ltr == "<i>\u202aمرحبا.\u200f\u202c</i>"
        window._on_undo(None, None)
        assert window.document.entries[0].text == wrapped_rtl
        window._on_redo(None, None)
        assert window.document.entries[0].text == wrapped_ltr

        window.activate_action("win.strip-bidi", None)
        stripped = window.document.entries[0].text
        assert stripped == "<i>مرحبا.</i>"
        window._on_undo(None, None)
        assert window.document.entries[0].text == wrapped_ltr
        window._on_redo(None, None)
        assert window.document.entries[0].text == stripped

    def test_rtl_inline_encoding_compat_fix_and_fix_all_are_undoable(self, window, tmp_path):
        rtl_ass = """[Script Info]
Title: RTL Compat Test
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,24,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,2,10,10,10,1
Style: HebrewStyle,Arial,24,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,2,10,10,10,177

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,مرحبا بالعالم
Dialogue: 0,0:00:02.00,0:00:04.00,Default,,0,0,0,,مرحبا {\\c&H0000FF&}بالعالم
Dialogue: 0,0:00:04.00,0:00:06.00,HebrewStyle,,0,0,0,,שלום {\\b1}עולם{\\b0}
Dialogue: 0,0:00:06.00,0:00:08.00,Default,,0,0,0,,{\\blur(25)}English blur
"""
        _open(window, tmp_path, "rtl_inline.ass", rtl_ass)
        rtl_issues = [
            i for i in window.compat_issues if i.code == "text.rtl_inline_encoding"
        ]
        assert [(i.fix["style"], i.entry_index) for i in rtl_issues] == [
            ("Default", 2),
            ("HebrewStyle", 3),
        ]

        # 1-click Fix on a single style updates only that style and is undoable.
        window._apply_compat_fix(rtl_issues[0])
        assert window.document.get_style_by_name("Default").encoding == -1
        assert window.document.get_style_by_name("HebrewStyle").encoding == 177
        remaining = [
            i for i in window.compat_issues if i.code == "text.rtl_inline_encoding"
        ]
        assert [i.fix["style"] for i in remaining] == ["HebrewStyle"]

        # Undo restores Default.encoding = 1 and re-surfaces both RTL issues.
        window._on_undo(None, None)
        assert window.document.get_style_by_name("Default").encoding == 1
        assert len([
            i for i in window.compat_issues if i.code == "text.rtl_inline_encoding"
        ]) == 2

        # Fix All updates both affected styles + blur in one undo step.
        window._apply_all_compat_fixes()
        assert window.document.get_style_by_name("Default").encoding == -1
        assert window.document.get_style_by_name("HebrewStyle").encoding == -1
        assert "\\blur(10)" in window.document.entries[3].text
        assert not any(i.fix for i in window.compat_issues)

        # Single Undo restores both styles and the blur text.
        window._on_undo(None, None)
        assert window.document.get_style_by_name("Default").encoding == 1
        assert window.document.get_style_by_name("HebrewStyle").encoding == 177
        assert "\\blur(25)" in window.document.entries[3].text
        assert len([
            i for i in window.compat_issues if i.code == "text.rtl_inline_encoding"
        ]) == 2

    def test_new_ass_and_ssa_documents_initialize_default_style_with_rtl_encoding(self, window):
        for fmt in (SubtitleFormat.ASS, SubtitleFormat.SSA):
            window._create_new_document(fmt)
            _pump()
            assert len(window.document.styles) == 1
            style = window.document.get_style_by_name("Default")
            assert style is not None
            assert style.fontname == window._preferences.default_font
            assert style.fontsize == window._preferences.default_fontsize
            assert style.encoding == -1

    def test_adding_inline_tag_on_rtl_word_auto_enables_encoding_minus_one_undoably(
        self, window, tmp_path
    ):
        rtl_ass = """[Script Info]
Title: RTL Auto Fix Test
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,24,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,2,10,10,10,1
Style: AltArabic,Arial,24,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,2,10,10,10,178

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:01.00,0:00:05.00,Default,,0,0,0,,سطر جديد
Dialogue: 0,0:00:06.00,0:00:10.00,Default,,0,0,0,,Hello world
"""
        _open(window, tmp_path, "rtl_auto.ass", rtl_ass)
        assert window.document.get_style_by_name("Default").encoding == 1
        assert window.document.get_style_by_name("AltArabic").encoding == 178

        # Editing an LTR cue with mid-line tags must NOT change Default.encoding.
        window._on_text_changed(None, 1, r"Hello {\fscx200}world{\fscx100}")
        assert window.document.get_style_by_name("Default").encoding == 1

        # Adding a mid-line tag to the second Arabic word automatically sets Default.encoding = -1.
        window.toasts.clear()
        window._on_text_changed(None, 0, r"سطر {\fscx200}جديد{\fscx100}")
        assert window.document.entries[0].text == r"سطر {\fscx200}جديد{\fscx100}"
        assert window.document.get_style_by_name("Default").encoding == -1
        assert window.document.get_style_by_name("AltArabic").encoding == 178
        assert any("Encoding = -1" in t for t in window.toasts)
        assert not any(
            i.code == "text.rtl_inline_encoding" for i in window.compat_issues
        )

        # Further tag value edits don't emit duplicate toasts because encoding is already -1.
        window.toasts.clear()
        window._on_text_changed(None, 0, r"سطر {\fscx250}جديد{\fscx100}")
        assert not any("Encoding = -1" in t for t in window.toasts)

        # Undo undoes the second edit, then undoes both the first tag edit and encoding=-1 together.
        window._on_undo(None, None)
        assert window.document.entries[0].text == r"سطر {\fscx200}جديد{\fscx100}"
        assert window.document.get_style_by_name("Default").encoding == -1

        window._on_undo(None, None)
        assert window.document.entries[0].text == "سطر جديد"
        assert window.document.get_style_by_name("Default").encoding == 1

        # Redo restores both the tag and encoding=-1.
        window._on_redo(None, None)
        assert window.document.entries[0].text == r"سطر {\fscx200}جديد{\fscx100}"
        assert window.document.get_style_by_name("Default").encoding == -1

        # Switching that tagged RTL cue to AltArabic (encoding=178) also enables encoding=-1 undoably.
        window._on_style_changed(None, 0, "AltArabic")
        assert window.document.entries[0].style == "AltArabic"
        assert window.document.get_style_by_name("AltArabic").encoding == -1

        window._on_undo(None, None)
        assert window.document.entries[0].style == "Default"
        assert window.document.get_style_by_name("AltArabic").encoding == 178

        # Multi-style change onto AltArabic also enables encoding=-1 undoably.
        window._on_multi_style_changed(None, [0, 1], "AltArabic")
        assert window.document.get_style_by_name("AltArabic").encoding == -1
        window._on_undo(None, None)
        assert window.document.get_style_by_name("AltArabic").encoding == 178
