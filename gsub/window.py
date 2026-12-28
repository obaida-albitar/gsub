"""
Main application window for the subtitle editor.

Following GNOME HIG, uses libadwaita widgets for a modern, native look.
"""

import gi
from gsub import __version__
from gsub.logger import get_logger

logger = get_logger(__name__)
gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
gi.require_version('PangoCairo', '1.0')

from gi.repository import Gtk, Adw, Gio, GLib, Gdk, PangoCairo
import copy
import html
import json
import os
import re
import tempfile
import threading
import unicodedata

from gsub.batch_logic import (
    batch_format_label,
    common_resolution,
    compatible_batch_formats,
    compute_shared_styles,
    count_clamped_entries,
)
from gsub.extractors import EXTENSION_FOR_FORMAT
from gsub.models import ASSStyle, SubtitleDocument, SubtitleEntry, SubtitleFormat, TimeCode
from gsub.parsers import SRTParser, ASSParser, VTTParser, parse_subtitle_document
from gsub.parsers.encoding import decode_subtitle_text, detect_subtitle_encoding
from gsub.commands import (
    CommandManager,
    CompositeCommand,
    AddEntryCommand,
    RemoveEntryCommand,
    DuplicateEntryCommand,
    MoveEntriesCommand,
    EditTimingCommand,
    EditMarginsCommand,
    EditEntryMetadataCommand,
    BatchTimingFixCommand,
    TransformTextCommand,
)
from gsub.commands.ass_commands import ReplaceASSHeaderCommand
from gsub.commands.batch_commands import BatchOperationsCommand, prune_batch_history
from gsub.commands.subtitle_commands import EditTextCommand, build_new_entry
from gsub.commands.translation_commands import TranslateEntriesCommand
from gsub.preferences import (
    AppPreferences,
    add_recent_file,
    clear_recent_files,
    get_recent_files,
    load_preferences,
    merge_player_conf,
    save_preferences,
)
from gsub.resources import (
    apply_color_scheme,
    get_ngettext,
    get_translator,
    template_resource_path,
)
from gsub.search import (
    SearchOptions,
    build_replace_command,
    find_matches,
    replacement_visible_text,
)
from gsub.shortcuts import accels_for_action, window_key_entries
from gsub.text_operations import SRT_BREAK_RE, SRT_TAG_RE
from gsub.timing import PlaybackSettings
from gsub.timing_operations import (
    enforce_min_gap,
    quantize_ms,
    resolve_overlaps,
    snap_to_next,
    step_ms_for_format,
)
from gsub.utils import is_video_content_type
from gsub.widgets.subtitle_list import SubtitleListView
from gsub.widgets.timeline import active_entry_at
from gsub.widgets.editor_panel import EditorPanel, map_match_to_editor_span
from gsub.widgets.dialogs import (
    ASSInfoDialog,
    ASSStylesDialog,
    BatchStylePropsDialog,
    BulkApplyStyleDialog,
    ScaleTimingDialog,
    TimeShiftDialog,
    TrackSelectionDialog,
    build_shortcuts_dialog,
)
from gsub.widgets.preferences_dialog import (
    ENCODING_CHOICES,
    PREFERENCES_PAGE_NAMES,
    PreferencesDialog,
)
from gsub.widgets.video_player import VideoPlayerWidget
from gsub.widgets.home_screen import HomeScreenView
from gsub.widgets.batch_file_list import BatchFileList
from gsub.widgets.batch_operations_panel import BatchOperationsPanel
from gsub.widgets.batch_confirm_dialog import BatchConfirmDialog
from gsub.widgets.batch_rename_dialog import BatchRenameDialog
from gsub.parsers.ass_validator import (
    validate_document,
    COLOR_FIELD_ATTR,
    CompatIssue,
    CompatSeverity,
    clamp_blur,
    find_styles_needing_rtl_encoding,
    strip_fsp,
    fix_color,
)
from gsub.font_coverage import collect_glyph_coverage_issues
from gsub.widgets.compatibility_panel import CompatibilityPanel
from gsub.recovery import atomic_write_text, encode_subtitle_bytes
from gsub.save_workflow import SaveWorkflowMixin
from gsub.timing_actions import TimingActionsMixin
from gsub.translation import (
    CueStatus,
    PROVIDER_ORDER,
    SecretStore,
    TranslationService,
    TranslationSession,
    TranslationSettings,
    suggest_translated_filename,
)

_ = get_translator()
ngettext = get_ngettext()

_TRANSLATION_STATUS_META: dict[CueStatus, tuple[str | None, str | None]] = {
    CueStatus.TRANSLATED: (_("Translated"), "translated"),
    CueStatus.EDITED: (_("Edited"), "edited"),
    CueStatus.FAILED: (_("Failed"), "failed"),
    CueStatus.SKIPPED: (_("Skipped"), "skipped"),
    CueStatus.UNTRANSLATED: (None, None),
}


def _reset_coalesce(command_manager) -> None:
    """Reset text-undo coalescing if the command manager supports it."""
    if hasattr(command_manager, "reset_coalesce"):
        command_manager.reset_coalesce()


def should_show_track_dialog(n_audio: int, n_subs: int) -> bool:
    """Return True when a video's track layout warrants the selection dialog.

    The dialog is useful to pick among multiple audio tracks or to choose an
    embedded subtitle track (to view or extract for editing). A single audio
    track with no embedded subtitles needs no user decision, so no dialog is
    shown for that (common) case.
    """
    return n_subs >= 1 or n_audio > 1


def _is_window_translating(window) -> bool:
    """Return True if ``window`` has an active translation worker (stub-safe)."""
    checker = getattr(window, "_is_translating", None)
    if callable(checker):
        return bool(checker())
    return GsubWindow._is_translating(window)


def _char_display_width(ch: str) -> int:
    """Return terminal-style column width for *ch* (2 for wide/fullwidth, 0 for combining)."""
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _display_width(text: str) -> int:
    """Return the approximate visual column width of *text*."""
    return sum(_char_display_width(ch) for ch in text)


def _take_prefix_width(text: str, budget: int) -> str:
    """Take the longest prefix of *text* whose display width is <= *budget*."""
    out = []
    used = 0
    for ch in text:
        w = _char_display_width(ch)
        if used + w > budget:
            break
        out.append(ch)
        used += w
    return "".join(out)


def _take_suffix_width(text: str, budget: int) -> str:
    """Take the longest suffix of *text* whose display width is <= *budget*."""
    out = []
    used = 0
    for ch in reversed(text):
        w = _char_display_width(ch)
        if used + w > budget:
            break
        out.append(ch)
        used += w
    out.reverse()
    start = 0
    while start < len(out) and unicodedata.combining(out[start]):
        start += 1
    return "".join(out[start:])


def _format_recent_menu_label(path: str, max_width: int = 36) -> str:
    """Format a recent file path for Gtk.PopoverMenu without inflating menu width.

    Middle-truncates long basenames while preserving the file extension so
    distinguishing episode suffixes and formats remain visible. Wide/CJK
    characters count as 2 columns via ``unicodedata.east_asian_width``.
    """
    name = os.path.basename(path) or path
    if max_width <= 0:
        return ""
    if _display_width(name) <= max_width:
        return name
    if max_width == 1:
        return "…"

    stem, ext = os.path.splitext(name)
    ext_width = _display_width(ext)
    if ext and stem and ext_width <= max_width // 3:
        avail = max_width - ext_width - 1  # 1 column for "…"
        head_budget = (avail * 3 + 2) // 5  # ~60% head, ~40% tail
        tail_budget = avail - head_budget
        head = _take_prefix_width(stem, head_budget)
        tail = _take_suffix_width(stem, tail_budget) if tail_budget > 0 else ""
        return f"{head}…{tail}{ext}"

    avail = max_width - 1
    head_budget = (avail + 1) // 2
    tail_budget = avail - head_budget
    head = _take_prefix_width(name, head_budget)
    tail = _take_suffix_width(name, tail_budget) if tail_budget > 0 else ""
    return f"{head}…{tail}"


def _has_ancestor(widget, widget_type) -> bool:
    """Return True when *widget* or any of its parents is an instance of *widget_type*."""
    cur = widget
    while cur is not None:
        if isinstance(cur, widget_type):
            return True
        cur = cur.get_parent()
    return False


def _is_editable_focus(widget) -> bool:
    """Return True when *widget* (or an ancestor) is an active text-editable widget."""
    cur = widget
    while cur is not None:
        if isinstance(cur, Gtk.Editable):
            return bool(cur.get_editable())
        if isinstance(cur, Gtk.TextView):
            return bool(cur.get_editable())
        cur = cur.get_parent()
    return False


def _disable_menu_button_focus_on_click(button) -> None:
    """Keep mouse clicks from trapping keyboard focus on a MenuButton toggle.

    The button remains focusable for Tab navigation, while pointer clicks
    return focus cleanly without leaving a MenuButton armed for Space.
    """
    if button is None:
        return
    button.set_focus_on_click(False)
    child = button.get_first_child()
    if child is not None:
        child.set_focus_on_click(False)


_KEYPAD_ALIASES = {
    int(Gdk.KEY_space): int(Gdk.KEY_KP_Space),
    int(Gdk.KEY_Delete): int(Gdk.KEY_KP_Delete),
    int(Gdk.KEY_Left): int(Gdk.KEY_KP_Left),
    int(Gdk.KEY_Right): int(Gdk.KEY_KP_Right),
}

_CAPTURE_VIDEO_ACTIONS = frozenset({
    "win.play-pause",
    "win.seek-nudge-back",
    "win.seek-nudge-forward",
    "win.seek-nudge-back-large",
    "win.seek-nudge-forward-large",
    "win.frame-step",
    "win.frame-back-step",
})

_ARROW_SEEK_ACTIONS = frozenset({
    "win.seek-nudge-back",
    "win.seek-nudge-forward",
    "win.seek-nudge-back-large",
    "win.seek-nudge-forward-large",
})


def _window_key_table(shortcuts_entries):
    """Build the (keyval, mods) -> action lookup for window-handled keys.

    Each entry accel is parsed with GTK's accelerator parser so the table
    speaks the same keyval/modifier language as the key events the window
    controller reports. Keypad equivalents (KP_Space, KP_Delete, KP_Left,
    KP_Right) are added alongside their primary keys. Returns {} when there
    are no window keys.
    """
    table = {}
    for shortcut in shortcuts_entries:
        for accel in shortcut.accels:
            valid, keyval, mods = Gtk.accelerator_parse(accel)
            if valid:
                kv = int(keyval)
                md = int(mods)
                table[(kv, md)] = shortcut.action
                kp = _KEYPAD_ALIASES.get(kv)
                if kp is not None:
                    table[(kp, md)] = shortcut.action
    return table


def _window_key_lookup(table, keyval, state):
    """Return the action name a key event dispatches to, or None.

    *state* is the raw modifier state of the key press. Only
    accelerator-relevant bits take part in the comparison — GTK's default
    accelerator mod mask (which includes Shift) — so modifier combos like
    Ctrl+Space or Shift+Space never trigger a plain "space" entry, and
    numlock/button masks are ignored.
    """
    mask = int(Gtk.accelerator_get_default_mod_mask()
               | Gdk.ModifierType.SHIFT_MASK)
    return table.get((int(keyval), int(state) & mask))


# Playback -> list highlight sync: minimum interval between active-entry
# lookups (microseconds).
_HIGHLIGHT_INTERVAL_US = 300_000

# Documents above this entry count run compatibility checks asynchronously
# (and debounced on edits) so opening and editing large files stays smooth.
_HEAVY_DOC_THRESHOLD = 5000

_BATCH_SEARCH_FIELDS: tuple[tuple[str, str], ...] = (
    ("visible", _("Visible Text")),
    ("raw", _("Raw Text / Tags")),
    ("style", _("Style")),
    ("actor", _("Actor")),
    ("effect", _("Effect")),
)


class _EncodingPickerDialog(Adw.Dialog):
    """Modal picker for choosing a text encoding when reopening or exporting."""

    def __init__(
        self,
        parent_window,
        *,
        title: str,
        subtitle: str,
        confirm_label: str,
        include_auto: bool,
        current_encoding: str = "utf-8",
        on_confirm=None,
    ):
        super().__init__()
        self.parent_window = parent_window
        self._on_confirm = on_confirm
        self._choices = [
            (code, label)
            for code, label in ENCODING_CHOICES
            if include_auto or code != "auto"
        ]
        codes = [code.lower().replace("_", "-") for code, _label in self._choices]
        raw_current = (current_encoding or "utf-8").strip()
        norm = raw_current.lower().replace("_", "-")
        if norm and norm not in codes and (include_auto or norm != "auto"):
            self._choices.append((raw_current, raw_current))
            codes.append(norm)
        self.set_title(title)
        self.set_content_width(440)
        self.set_content_height(320)

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        cancel_btn = Gtk.Button(label=_("Cancel"))
        cancel_btn.connect("clicked", lambda _b: self.close())
        self.confirm_btn = Gtk.Button(label=confirm_label)
        self.confirm_btn.add_css_class("suggested-action")
        self.confirm_btn.connect("clicked", self._on_apply)
        header.pack_start(cancel_btn)
        header.pack_end(self.confirm_btn)
        toolbar.add_top_bar(header)

        page = Adw.PreferencesPage()
        group = Adw.PreferencesGroup(
            title=GLib.markup_escape_text(title),
            description=GLib.markup_escape_text(subtitle),
        )
        self.encoding_row = Adw.ComboRow(
            title=_("Character Encoding"),
            model=Gtk.StringList.new([_(label) for _code, label in self._choices]),
        )
        idx = codes.index(norm) if norm in codes else 0
        self.encoding_row.set_selected(idx)
        group.add(self.encoding_row)
        page.add(group)
        toolbar.set_content(page)
        self.set_child(toolbar)

    def _on_apply(self, _btn):
        idx = int(self.encoding_row.get_selected())
        code = self._choices[idx][0] if 0 <= idx < len(self._choices) else "utf-8"
        self.close()
        if callable(self._on_confirm):
            self._on_confirm(code)


class BatchFindReplaceDialog(Adw.Dialog):
    """Find and replace across all checked batch files as a single undoable step."""

    PREVIEW_LIMIT = 100

    def __init__(self, parent_window, items, on_apply=None, on_close=None):
        super().__init__()
        self.parent_window = parent_window
        self.items = list(items)
        self.on_apply = on_apply
        self.on_close = on_close
        self._matches_by_item: list[tuple[object, list]] = []
        self._search_error: str | None = None
        self._replacement_error: str | None = None

        self.set_title(_("Batch Find and Replace"))
        self.set_content_width(640)
        self.set_content_height(600)

        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())
        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=12,
            margin_top=12,
            margin_bottom=18,
            margin_start=18,
            margin_end=18,
        )
        toolbar.set_content(box)
        self.set_child(toolbar)

        self.search_entry = Gtk.SearchEntry(placeholder_text=_("Find across selected batch files…"))
        self.replace_entry = Gtk.Entry(placeholder_text=_("Replace with (empty removes matches)"))
        box.append(self.search_entry)
        box.append(self.replace_entry)

        options = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self.case_sensitive = Gtk.CheckButton(label=_("Match case"))
        self.whole_words = Gtk.CheckButton(label=_("Whole words"))
        self.regex_check = Gtk.CheckButton(label=_("Regex"))
        for ctrl in (self.case_sensitive, self.whole_words, self.regex_check):
            options.append(ctrl)
        box.append(options)

        scope_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        scope_row.append(Gtk.Label(label=_("Search in:"), xalign=0))
        self.field_dropdown = Gtk.DropDown(
            model=Gtk.StringList.new([label for _code, label in _BATCH_SEARCH_FIELDS]),
            hexpand=True,
        )
        scope_row.append(self.field_dropdown)
        box.append(scope_row)

        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.count_label = Gtk.Label(xalign=0, hexpand=True)
        self.replace_all_button = Gtk.Button(label=_("Replace All"))
        self.replace_all_button.add_css_class("suggested-action")
        actions.append(self.count_label)
        actions.append(self.replace_all_button)
        box.append(actions)

        self.preview_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.preview_list.add_css_class("boxed-list")
        scrolled = Gtk.ScrolledWindow(
            vexpand=True,
            min_content_height=160,
            hscrollbar_policy=Gtk.PolicyType.NEVER,
        )
        scrolled.set_child(self.preview_list)
        box.append(scrolled)

        self.error_label = Gtk.Label(wrap=True, xalign=0, visible=False)
        self.error_label.add_css_class("error")
        box.append(self.error_label)

        self.search_entry.connect("changed", lambda _e: self.refresh())
        self.replace_entry.connect("changed", lambda _e: self._rebuild_preview())
        for ctrl in (self.case_sensitive, self.whole_words, self.regex_check):
            ctrl.connect("toggled", lambda _b: self.refresh())
        self.field_dropdown.connect("notify::selected", lambda _d, _p: self.refresh())
        self.replace_all_button.connect("clicked", self._replace_all)
        self.connect("closed", lambda _d: self.on_close() if callable(self.on_close) else None)
        self.refresh()

    def _current_field(self) -> str:
        idx = int(self.field_dropdown.get_selected())
        if 0 <= idx < len(_BATCH_SEARCH_FIELDS):
            return _BATCH_SEARCH_FIELDS[idx][0]
        return "visible"

    def refresh(self) -> None:
        query = self.search_entry.get_text()
        options = SearchOptions(
            case_sensitive=self.case_sensitive.get_active(),
            whole_words=self.whole_words.get_active(),
            regex=self.regex_check.get_active(),
            field=self._current_field(),
        )
        self._search_error = None
        self._matches_by_item = []
        if query:
            try:
                for item in self.items:
                    matches = find_matches(item.document, query, options)
                    if matches:
                        self._matches_by_item.append((item, matches))
            except ValueError as err:
                self._search_error = str(err)
                self._matches_by_item = []
        self._rebuild_preview()

    def _rebuild_preview(self) -> None:
        while (child := self.preview_list.get_first_child()) is not None:
            self.preview_list.remove(child)
        self.error_label.set_visible(False)
        if self._search_error:
            self.count_label.set_text(_("Invalid search pattern"))
            self.replace_all_button.set_sensitive(False)
            self.error_label.set_text(self._search_error)
            self.error_label.set_visible(True)
            return

        total_matches = sum(len(ms) for _item, ms in self._matches_by_item)
        total_files = len(self._matches_by_item)
        if not self.search_entry.get_text():
            self.count_label.set_text(_("Enter text to find"))
        elif total_matches == 0:
            self.count_label.set_text(_("No matches"))
        else:
            self.count_label.set_text(
                _("%(matches)d match(es) across %(files)d file(s)")
                % {"matches": total_matches, "files": total_files}
            )

        field_name = self._current_field()
        raw_repl = self.replace_entry.get_text()
        use_regex = self.regex_check.get_active()
        repl_err = None
        shown = 0
        for item, matches in self._matches_by_item:
            for match in matches:
                if shown >= self.PREVIEW_LIMIT:
                    break
                try:
                    repl_display = replacement_visible_text(
                        raw_repl,
                        item.document.format,
                        field_name=field_name,
                        match=match if use_regex else None,
                    )
                except ValueError as err:
                    repl_err = str(err)
                    repl_display = raw_repl
                row = Adw.ActionRow(
                    title=f"{item.filename} · #{match.position + 1}",
                )
                row.set_use_markup(False)
                left = max(0, match.start - 30)
                right = min(len(match.visible_text), match.end + 30)
                before = match.visible_text[left:right].replace("\n", " ↵ ")
                after = (
                    match.visible_text[left:match.start]
                    + repl_display
                    + match.visible_text[match.end:right]
                ).replace("\n", " ↵ ")
                row.set_subtitle(
                    _("Before: %(before)s\nAfter: %(after)s")
                    % {"before": before, "after": after}
                )
                row.set_subtitle_lines(2)
                self.preview_list.append(row)
                shown += 1
            if shown >= self.PREVIEW_LIMIT:
                break

        self._replacement_error = repl_err
        if repl_err:
            self.error_label.set_text(repl_err)
            self.error_label.set_visible(True)
        self.replace_all_button.set_sensitive(
            total_matches > 0 and callable(self.on_apply) and not repl_err
        )

    def _replace_all(self, _btn=None) -> None:
        if not self._matches_by_item or not callable(self.on_apply):
            return
        replacement = self.replace_entry.get_text()
        commands = []
        try:
            for item, matches in self._matches_by_item:
                cmd = build_replace_command(item.document, matches, replacement)
                if cmd is not None:
                    commands.append(cmd)
        except ValueError as err:
            self.error_label.set_text(str(err))
            self.error_label.set_visible(True)
            return
        if not commands:
            self.error_label.set_text(_("The replacement would not change any text."))
            self.error_label.set_visible(True)
            return
        composite = CompositeCommand(
            commands,
            _("Batch replace in %d file(s)") % len(commands),
        )
        self.on_apply(composite)
        self.close()


@Gtk.Template(resource_path=template_resource_path('window'))
class GsubWindow(SaveWorkflowMixin, TimingActionsMixin, Adw.ApplicationWindow):
    """Main application window."""

    __gtype_name__ = 'GsubWindow'

    # Template children (the static scaffold; child widgets are packed in code).
    toolbar_view = Gtk.Template.Child()
    banner = Gtk.Template.Child()
    header_bar = Gtk.Template.Child()
    menu_button = Gtk.Template.Child()
    title_stack = Gtk.Template.Child()
    title_widget = Gtk.Template.Child()
    view_switcher = Gtk.Template.Child()
    header_start_stack = Gtk.Template.Child()
    toast_overlay = Gtk.Template.Child()
    content_stack = Gtk.Template.Child()
    bottom_bar = Gtk.Template.Child()
    file_label = Gtk.Template.Child()
    status_bar = Gtk.Template.Child()

    def __init__(self, **kwargs):
        super().__init__(**kwargs)

        # Application state
        self.document: SubtitleDocument = None
        self.command_manager = CommandManager()
        self.batch_command_manager = CommandManager()
        self._batch_saved_content = {}
        self._batch_items_by_id = {}
        self._raw_file_bytes = None
        self._quality_dialog = None
        self._replace_dialog = None
        self.current_file = None
        self.current_video_file = None
        self.video_visible = False
        self.current_view = "home"  # "home", "editor", or "batch"
        self.batch_format = None  # SubtitleFormat of batch files
        self.compat_issues = []
        self._compat_generation = 0
        self._compat_timeout_id = None
        self._compat_panel_dirty = False

        # Load saved config & unified preferences
        config = self._load_config()
        config_dir = self._get_config_dir()
        self._preferences = merge_player_conf(load_preferences(config_dir), config_dir)
        self._secret_store = SecretStore(config_dir=config_dir)
        self._translation_service = TranslationService(secret_store=self._secret_store)
        self._translation_session = TranslationSession()
        self._translation_panel = None
        self._batch_translate_dialog = None
        self._preferences_dialog = None
        self._window_closing = False
        self._translation_busy = False
        self._reference_visible: bool = False
        self._reference_dismissed_by_user: bool = False
        self._reference_hidden_while_empty: bool = False
        self._navigating_from_translation_panel: bool = False
        self._translated_text_by_entry: dict[object, set[str]] = {}
        self.last_directory = config.get("last_directory")
        self._list_pane_position = config.get("list_pane_position", 440)

        # Playback <-> subtitle list sync state (position highlight).
        self._last_highlight_time = 0
        self._active_highlight = -1

        # Set up window properties
        width = config.get("window_width", 1200)
        height = config.get("window_height", 800)
        self.set_default_size(width, height)
        if config.get("window_maximized", False):
            self.maximize()
        self.set_title("Gsub")
        self.connect("close-request", self._on_close_request)
        self.connect("unrealize", self._on_window_unrealize)
        self.connect("notify::visible-dialog", self._on_visible_dialog_changed)

        # Wire the dynamic child widgets into the templated scaffold.
        self._build_ui()
        self._apply_preferences(self._preferences, sync_player_prefs=False)
        self._refresh_recent_files()
        self._update_header_bar()
        self._setup_actions()
        self._setup_window_key_controller()
        self._update_title()
        self._update_format_actions()
        self._update_document_actions()
        self._update_undo_redo_buttons()
        self._init_save_workflow()

    def _cleanup_on_close(self):
        """Cancel timers and in-flight translation/background work on teardown."""
        self._window_closing = True
        self._cancel_compat_refresh()
        self._stop_recovery_timer()
        panel = getattr(self, "_translation_panel", None)
        if panel is not None:
            if hasattr(panel, "cancel_and_invalidate"):
                panel.cancel_and_invalidate()
            elif panel.is_running:
                panel.cancel_translation()
            panel.set_document(None, None)
        batch_dialog = getattr(self, "_batch_translate_dialog", None)
        if batch_dialog is not None:
            if hasattr(batch_dialog, "cancel_and_invalidate"):
                batch_dialog.cancel_and_invalidate()
            elif batch_dialog.is_running():
                batch_dialog.cancel()
        self._translation_busy = False

    def _on_window_unrealize(self, _window):
        """Ensure background timers and translation workers stop even if C destroy() runs."""
        self._cleanup_on_close()
        if hasattr(self, "editor_panel") and self.editor_panel is not None:
            self.editor_panel.cleanup()

    def destroy(self):
        """Cancel timers and in-flight background work before tearing down."""
        self._cleanup_on_close()
        if hasattr(self, "editor_panel") and self.editor_panel is not None:
            self.editor_panel.cleanup()
        super().destroy()

    def _on_close_request(self, window):
        """Cancel active translation work when closing, after save-guard check."""
        should_keep_open = super()._on_close_request(window)
        if not should_keep_open:
            self._cleanup_on_close()
        return should_keep_open

    @staticmethod
    def _build_history_group(undo_tooltip, redo_tooltip):
        """Use the same compact linked controls in both editing modes."""
        group = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        group.add_css_class("linked")
        group.set_margin_start(6)
        buttons = []
        for icon, tooltip, action in (
            ("edit-undo-symbolic", undo_tooltip, "win.undo"),
            ("edit-redo-symbolic", redo_tooltip, "win.redo"),
        ):
            button = Gtk.Button(icon_name=icon)
            button.set_tooltip_text(tooltip)
            button.set_action_name(action)
            button.set_sensitive(False)
            group.append(button)
            buttons.append(button)
        return group, *buttons

    def _build_header_start_stack(self):
        """Build the three per-view header layouts and add them to the
        header_start_stack via add_named() (Gtk.Stack page names only resolve
        when set this way, not from the template)."""
        # Home page: empty (no start buttons)
        home_header = Gtk.Box()
        self.header_start_stack.add_named(home_header, "home")

        # Editor page: Open/Save + Undo/Redo + Video toggle
        editor_header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)

        file_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        file_box.add_css_class("linked")

        open_button = Gtk.Button()
        open_button.set_icon_name("document-open-symbolic")
        open_button.set_tooltip_text(_("Open Subtitle (Ctrl+O)"))
        open_button.set_action_name("win.open")
        file_box.append(open_button)

        self.save_button = Gtk.Button()
        self.save_button.set_icon_name("media-floppy-symbolic")
        self.save_button.set_tooltip_text(_("Save (Ctrl+S)"))
        self.save_button.set_action_name("win.save")
        file_box.append(self.save_button)

        editor_header.append(file_box)

        undo_redo_box, self.undo_button, self.redo_button = self._build_history_group(
            _("Undo (Ctrl+Z)"), _("Redo (Ctrl+Shift+Z)"))
        editor_header.append(undo_redo_box)

        self.video_button = Gtk.ToggleButton()
        self.video_button.set_icon_name("video-display-symbolic")
        self.video_button.set_tooltip_text(_("Toggle Video Player (Ctrl+Shift+V)"))
        self.video_button.connect('toggled', self._on_video_toggle)
        self.video_button.set_margin_start(6)
        editor_header.append(self.video_button)

        self.compat_btn = Gtk.Button()
        self.compat_btn.add_css_class("compat-button")
        self.compat_btn.set_margin_start(6)
        self.compat_btn.connect('clicked', self._on_compat_toggle)

        # Mirror libadwaita's AdwIndicatorBin layout: a 24x24 box keeps the
        # icon centred while the badge sits at its top-end, overlapping the
        # icon's top-right corner. The box reserves the badge's space, which
        # avoids the clipping that negative margins cause (GTK shrinks the
        # label below its font height).
        compat_overlay = Gtk.Overlay()
        compat_box = Gtk.CenterBox()
        compat_box.set_size_request(24, 24)
        self.compat_icon = Gtk.Image.new_from_icon_name("dialog-warning-symbolic")
        compat_box.set_center_widget(self.compat_icon)
        compat_overlay.set_child(compat_box)

        self.compat_badge = Gtk.Label()
        self.compat_badge.add_css_class("compat-badge")
        self.compat_badge.set_halign(Gtk.Align.END)
        self.compat_badge.set_valign(Gtk.Align.START)
        self.compat_badge.set_visible(False)
        compat_overlay.add_overlay(self.compat_badge)

        self.compat_btn.set_child(compat_overlay)
        editor_header.append(self.compat_btn)
        self._update_compat_button()

        style_menu = Gio.Menu()
        style_menu.append(_("Edit Styles…"), "win.ass-styles")
        style_menu.append(_("Edit Style Properties in Bulk…"), "win.batch-style-props")
        style_menu.append(_("Script Info…"), "win.ass-info")
        self.styles_button = Gtk.MenuButton(label=_("Styles"), menu_model=style_menu,
                                           tooltip_text=_("ASS/SSA Styles and Script Info"),
                                           margin_start=6, visible=False)
        _disable_menu_button_focus_on_click(self.styles_button)
        _disable_menu_button_focus_on_click(self.menu_button)
        editor_header.append(self.styles_button)

        quality_button = Gtk.Button(icon_name="document-properties-symbolic")
        quality_button.set_tooltip_text(_("Subtitle Quality Check (Ctrl+Shift+Q)"))
        quality_button.set_action_name("win.quality-check")
        quality_button.set_margin_start(6)
        editor_header.append(quality_button)

        translate_button = Gtk.Button(icon_name="gsub-translate-symbolic")
        translate_button.set_tooltip_text(_("Translate Subtitles (Ctrl+Alt+T)"))
        translate_button.set_action_name("win.translate")
        translate_button.set_margin_start(6)
        self.translate_button = translate_button
        editor_header.append(translate_button)

        editor_home_button = Gtk.Button(icon_name="go-home-symbolic")
        editor_home_button.set_tooltip_text(_("Home Screen (Ctrl+Shift+H)"))
        editor_home_button.set_action_name("win.home")
        editor_home_button.set_margin_start(6)
        editor_header.append(editor_home_button)

        self.header_start_stack.add_named(editor_header, "editor")

        # Batch page: the same icon-only file/history groups as the editor.
        batch_header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        batch_file_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        batch_file_box.add_css_class("linked")
        self.batch_add_button = Gtk.Button(icon_name="list-add-symbolic")
        self.batch_add_button.set_tooltip_text(
            _("Add subtitle files to the batch (Ctrl+Shift+A)")
        )
        self.batch_add_button.update_property(
            [Gtk.AccessibleProperty.LABEL], [_("Add Files")])
        self.batch_add_button.set_action_name("win.batch-add-files")
        batch_file_box.append(self.batch_add_button)
        batch_header.append(batch_file_box)
        batch_history, self.batch_undo_button, self.batch_redo_button = self._build_history_group(
            _("Undo Batch Operations (Ctrl+Z)"), _("Redo Batch Operations (Ctrl+Shift+Z)"))
        batch_header.append(batch_history)

        batch_home_button = Gtk.Button(icon_name="go-home-symbolic")
        batch_home_button.set_tooltip_text(_("Home Screen (Ctrl+Shift+H)"))
        batch_home_button.set_action_name("win.home")
        batch_home_button.set_margin_start(6)
        batch_header.append(batch_home_button)

        self.header_start_stack.add_named(batch_header, "batch")

    def _build_ui(self):
        """Instantiate the dynamic child widgets and pack them into the
        templated scaffold. The static layout (toolbar view, header bar,
        view stack, bottom bar) is defined in window.blp; the per-view
        header layouts are built here via add_named() so their stack page
        names resolve correctly."""

        # Header start buttons - use a stack to switch between views.
        self._build_header_start_stack()

        # --- Content pages: Home, switcher views, Compatibility ---
        self.view_stack = Adw.ViewStack()
        self.content_stack.add_named(self.view_stack, "main")

        # --- Home page ---
        self.home_screen = HomeScreenView()
        self.home_screen.connect('open-file', lambda w: self._navigate_to_editor())
        self.home_screen.connect('open-batch', lambda w: self._navigate_to_batch())
        self.home_screen.connect('recent-file-activated', self._on_recent_file_activated)
        self.home_screen.connect('clear-recent-requested', self._on_clear_recent_requested)
        self._attach_file_drop_target(self.home_screen, self._on_home_files_drop)
        self.content_stack.add_named(self.home_screen, "home")

        # --- Editor page (single-file editing) ---
        main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

        # Editing area - horizontal split (list + editor with video)
        self.paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        self.paned.set_vexpand(True)
        self.paned.set_position(self._list_pane_position)
        self.paned.set_shrink_start_child(False)
        self.paned.set_shrink_end_child(False)
        self.paned.set_resize_start_child(False)
        self.paned.set_resize_end_child(True)
        main_box.append(self.paned)
        self._attach_file_drop_target(main_box, self._on_editor_files_drop)

        # Left side: Subtitle list with card container. Until a document is
        # opened or created, an empty state offers the New/Open entry points
        # instead of a blank, dead list.
        list_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        list_container.add_css_class("background")

        # Header above the list: title/count, entry actions and list tools.
        self.list_header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.list_header.set_margin_start(12)
        self.list_header.set_margin_end(6)
        self.list_header.set_margin_top(6)
        self.list_header.set_margin_bottom(6)
        self.list_header.set_visible(False)

        list_title = Gtk.Label(label=_("Subtitles"))
        list_title.add_css_class("heading")
        self.list_header.append(list_title)

        self.list_count_label = Gtk.Label()
        self.list_count_label.add_css_class("dim-label")
        self.list_header.append(self.list_count_label)

        list_spacer = Gtk.Box()
        list_spacer.set_hexpand(True)
        self.list_header.append(list_spacer)

        list_actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        list_actions.add_css_class("linked")

        add_button = Gtk.Button()
        add_button.set_icon_name("list-add-symbolic")
        add_button.set_tooltip_text(_("Add Subtitle (Ctrl+Shift+N)"))
        add_button.set_action_name("win.add-entry")
        list_actions.append(add_button)

        duplicate_button = Gtk.Button()
        duplicate_button.set_icon_name("edit-copy-symbolic")
        duplicate_button.set_tooltip_text(_("Duplicate Subtitle (Ctrl+D)"))
        duplicate_button.set_action_name("win.duplicate-entry")
        list_actions.append(duplicate_button)

        remove_button = Gtk.Button()
        remove_button.set_icon_name("list-remove-symbolic")
        remove_button.set_tooltip_text(_("Remove Subtitle (Delete)"))
        remove_button.set_action_name("win.remove-entry")
        list_actions.append(remove_button)

        self.list_header.append(list_actions)

        find_button = Gtk.Button(icon_name="edit-find-symbolic", action_name="win.find",
                                 tooltip_text=_("Find in Subtitles (Ctrl+F)"))
        find_button.update_property([Gtk.AccessibleProperty.LABEL], [_("Find in Subtitles")])
        self.list_header.append(find_button)

        list_tools = Gio.Menu()
        cue_tools = Gio.Menu()
        cue_tools.append(_("Split Subtitle at Cursor"), "win.split-entry")
        cue_tools.append(_("Merge Selected Subtitles"), "win.merge-entries")
        cue_tools.append(_("Rebalance Text"), "win.rebalance-text")
        transform_menu = Gio.Menu()
        transform_menu.append(_("UPPERCASE"), "win.transform-case-upper")
        transform_menu.append(_("lowercase"), "win.transform-case-lower")
        transform_menu.append(_("Title Case"), "win.transform-case-title")
        transform_menu.append(_("Sentence case"), "win.transform-case-sentence")
        transform_menu.append(_("Strip Formatting Tags"), "win.strip-tags")
        transform_menu.append(_("Strip SDH Annotations"), "win.strip-sdh")
        bidi_section = Gio.Menu()
        bidi_section.append(_("Fix RTL Punctuation"), "win.fix-rtl-punctuation")
        bidi_section.append(_("Wrap as RTL"), "win.wrap-rtl")
        bidi_section.append(_("Wrap as LTR"), "win.wrap-ltr")
        bidi_section.append(_("Strip BiDi Controls"), "win.strip-bidi")
        transform_menu.append_section(_("RTL / BiDi"), bidi_section)
        cue_tools.append_submenu(_("Transform Text"), transform_menu)
        list_tools.append_section(None, cue_tools)
        timing_tools = Gio.Menu()
        timing_tools.append(_("Shift Subtitle Times…"), "win.time-shift")
        timing_tools.append(_("Change Framerate / Stretch Time…"), "win.scale-timing")
        timing_tools.append(_("Resolve Overlaps"), "win.resolve-overlaps")
        timing_tools.append(_("Enforce Minimum Gap"), "win.enforce-min-gap")
        timing_tools.append(_("Snap End to Next Start"), "win.snap-to-next")
        timing_tools.append(_("Sort by Start Time"), "win.sort-by-time")
        list_tools.append_section(None, timing_tools)
        translation_tools = Gio.Menu()
        translation_tools.append(_("Translate Subtitles…"), "win.translate")
        translation_tools.append(_("Load Reference Subtitle…"), "win.load-reference-subtitle")
        translation_tools.append(_("Show Original Reference"), "win.toggle-reference")
        translation_tools.append(_("Clear Reference"), "win.clear-reference")
        list_tools.append_section(None, translation_tools)
        self.tools_button = Gtk.MenuButton(icon_name="view-more-symbolic", menu_model=list_tools,
                                           tooltip_text=_("Subtitle Tools"))
        self.tools_button.update_property([Gtk.AccessibleProperty.LABEL], [_("Subtitle Tools")])
        _disable_menu_button_focus_on_click(self.tools_button)
        self.list_header.append(self.tools_button)
        list_container.append(self.list_header)

        self.list_stack = Gtk.Stack()
        self.subtitle_list = SubtitleListView()
        self.subtitle_list.connect('entry-selected', self._on_entry_selected)
        self.subtitle_list.connect('entry-activated', self._on_entry_activated)
        self.subtitle_list.connect('selection-changed', self._on_subtitle_selection_changed)
        self.list_stack.add_named(self.subtitle_list, "list")
        self.list_stack.add_named(self._build_list_empty_page(), "empty")
        self.list_stack.set_visible_child_name("empty")
        list_container.append(self.list_stack)
        # Proofreading shares the list pane so the text editor and video stay
        # available while reviewing, without squeezing a third column in.
        self.review_stack = Gtk.Stack(hhomogeneous=False, vhomogeneous=False)
        self.review_stack.set_vexpand(True)
        self.review_stack.add_named(list_container, "subtitles")
        self.quality_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.review_stack.add_named(self.quality_container, "quality")
        self.translation_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.review_stack.add_named(self.translation_container, "translation")
        self.review_stack.set_visible_child_name("subtitles")
        self.paned.set_start_child(self.review_stack)

        # Right side: Video player at top, editor panel below - use vertical paned for resizing
        self.right_paned = Gtk.Paned(orientation=Gtk.Orientation.VERTICAL)
        self.right_paned.set_vexpand(True)
        self.right_paned.set_shrink_start_child(True)  # Allow collapsing
        self.right_paned.set_shrink_end_child(False)
        self.right_paned.set_resize_start_child(True)
        self.right_paned.set_resize_end_child(True)
        self.right_paned.set_position(0)  # Start collapsed

        # Video player at the top (initially hidden) in a container
        video_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        video_container.add_css_class("background")
        video_container.set_visible(False)  # Hide container by default
        self.video_container = video_container  # Store reference
        self.video_player = VideoPlayerWidget()
        # Show the unified track-selection dialog once mpv has parsed the
        # loaded video's track list (replaces the old timeout-based checks).
        self.video_player.connect('tracks-ready', self._on_tracks_ready)
        # Highlight the subtitle under the playhead while playing.
        self.video_player.connect('position-changed', self._on_player_position_changed)
        # Timeline region interactions: Ctrl+drag adjusts timing (undoable),
        # Ctrl+click selects the entry.
        self.video_player.connect('region-adjusted', self._on_region_adjusted)
        self.video_player.connect('regions-adjusted', self._on_regions_adjusted)
        self.video_player.connect('region-selected', self._on_region_selected)
        self.video_player.connect('region-created', self._on_region_created)
        self.video_player.connect('media-error', self._on_media_error)
        video_container.append(self.video_player)
        self.right_paned.set_start_child(video_container)

        # Editor panel below video player in a scrolled window
        editor_scroll = Gtk.ScrolledWindow()
        editor_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        editor_scroll.set_vexpand(True)
        editor_scroll.add_css_class("background")

        self.editor_panel = EditorPanel()
        self.editor_panel.connect('text-changed', self._on_text_changed)
        self.editor_panel.connect('timing-changed', self._on_timing_changed)
        self.editor_panel.connect('style-changed', self._on_style_changed)
        self.editor_panel.connect('position-changed', self._on_position_changed)
        self.editor_panel.connect('entry-metadata-changed', self._on_entry_metadata_changed)
        self.editor_panel.connect('multi-style-changed', self._on_multi_style_changed)
        self.editor_panel.connect('multi-metadata-changed', self._on_multi_metadata_changed)
        self.editor_panel.connect('multi-position-changed', self._on_multi_position_changed)
        self.editor_panel.connect('translate-cue-requested', self._on_editor_translate_cue)
        self.editor_panel.connect('revert-cue-requested', self._on_editor_revert_cue)
        self.editor_panel.connect('close-reference-requested', self._on_editor_close_reference)
        editor_scroll.set_child(self.editor_panel)
        self.right_paned.set_end_child(editor_scroll)

        self.paned.set_end_child(self.right_paned)

        # --- Compatibility page ---
        self.compat_panel = CompatibilityPanel()
        self.compat_panel.on_fix = self._apply_compat_fix
        self.compat_panel.on_select = self._on_compat_issue_selected
        self.compat_panel.on_fix_all = self._apply_all_compat_fixes
        self.content_stack.add_named(self.compat_panel, "compatibility")

        # --- Batch page ---
        batch_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

        self.batch_paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        self.batch_paned.set_vexpand(True)
        self.batch_paned.set_position(480)  # roomy default for long file names
        batch_box.append(self.batch_paned)
        self._attach_file_drop_target(batch_box, self._on_batch_files_drop)

        # Left side: batch file list
        batch_list_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        batch_list_container.add_css_class("background")
        self.batch_file_list = BatchFileList()
        self.batch_file_list.connect('selection-changed', self._on_batch_selection_changed)
        self.batch_file_list.connect('files-changed', self._on_batch_files_changed)
        self.batch_file_list.connect('add-files-requested', lambda _w: self._on_batch_add_files())
        self.batch_file_list.connect('open-in-editor', self._on_batch_open_in_editor)
        batch_list_container.append(self.batch_file_list)
        self.batch_paned.set_start_child(batch_list_container)

        # Right side: batch operations
        batch_ops_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        batch_ops_container.add_css_class("background")
        self.batch_operations = BatchOperationsPanel()
        self.batch_operations.connect('operations-changed', self._on_batch_ops_changed)
        self.batch_operations.connect('find-replace-requested', lambda _w: self._on_batch_find_replace())
        self.batch_operations.connect('translate-requested', self._on_batch_translate_requested)
        batch_ops_container.append(self.batch_operations)

        # Keep the actions within reach while scrolling through settings.
        batch_button_box = self.batch_operations.action_box
        batch_apply_btn = Gtk.Button(
            label=_("Apply…"),
            tooltip_text=_("Apply operations to selected files"),
        )
        batch_apply_btn.add_css_class("suggested-action")
        batch_apply_btn.connect('clicked', lambda b: self._on_batch_apply())
        self.batch_apply_btn = batch_apply_btn
        self.batch_apply_btn.set_sensitive(False)
        batch_button_box.append(batch_apply_btn)

        batch_save_btn = Gtk.Button(label=_("Save Selected"))
        batch_save_btn.connect('clicked', lambda b: self._on_batch_save_all())
        self.batch_save_btn = batch_save_btn
        self.batch_save_btn.set_sensitive(False)
        batch_button_box.append(batch_save_btn)

        batch_save_as_btn = Gtk.Button(label=_("Save Selected As…"))
        batch_save_as_btn.connect('clicked', lambda b: self._on_batch_save_all_as())
        self.batch_save_as_btn = batch_save_as_btn
        self.batch_save_as_btn.set_sensitive(False)
        batch_button_box.append(batch_save_as_btn)

        self.batch_paned.set_end_child(batch_ops_container)

        # Start disabled: no files are loaded yet.
        self._update_batch_action_buttons()

        # --- Switcher views (Editor + Batch Operations) ---
        editor_page = self.view_stack.add_titled(main_box, "editor", _("Editor"))
        editor_page.set_icon_name("document-edit-symbolic")
        batch_page = self.view_stack.add_titled(batch_box, "batch", _("Batch"))
        batch_page.set_icon_name("gsub-documents-symbolic")
        self.view_stack.set_visible_child_name("editor")
        self.view_switcher.set_stack(self.view_stack)
        self.view_stack.connect("notify::visible-child", self._on_view_switched)

        # Set default view to home
        self.content_stack.set_visible_child_name("home")

        self._update_bottom_bar()

    def _build_list_empty_page(self):
        """Build the placeholder shown in the editor view before any document
        is opened, with New/Open buttons as entry points."""
        page = Adw.StatusPage()
        page.set_icon_name("document-edit-symbolic")
        page.set_title(_("No File Open"))
        page.set_description(_("Create a new subtitle file or open an existing one."))

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        box.set_halign(Gtk.Align.CENTER)

        new_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        new_box.add_css_class("linked")
        new_button = Gtk.Button(label=_("New"))
        new_button.set_action_name("win.new")
        new_box.append(new_button)

        new_fmt_menu = Gio.Menu()
        new_fmt_menu.append(_("New SRT Subtitle"), "win.new-srt")
        new_fmt_menu.append(_("New ASS Subtitle"), "win.new-ass")
        new_fmt_menu.append(_("New SSA Subtitle"), "win.new-ssa")
        new_fmt_menu.append(_("New WebVTT Subtitle"), "win.new-vtt")
        self.new_fmt_button = Gtk.MenuButton(menu_model=new_fmt_menu)
        self.new_fmt_button.set_tooltip_text(_("Choose New Subtitle Format"))
        _disable_menu_button_focus_on_click(self.new_fmt_button)
        new_box.append(self.new_fmt_button)
        box.append(new_box)

        open_button = Gtk.Button(label=_("Open"))
        open_button.add_css_class("suggested-action")
        open_button.set_action_name("win.open")
        box.append(open_button)

        page.set_child(box)
        return page

    def _create_home_menu(self):
        """Create the primary menu for the home view."""
        menu = Gio.Menu()
        app_section = Gio.Menu()
        app_section.append(_("Preferences…"), "win.preferences")
        app_section.append(_("Keyboard Shortcuts"), "win.show-help-overlay")
        app_section.append(_("About Gsub"), "win.about")
        menu.append_section(None, app_section)
        return menu

    def _create_batch_menu(self):
        """Create the primary menu for the batch view."""
        menu = Gio.Menu()
        file_section = Gio.Menu()
        file_section.append(_("Add Files…"), "win.batch-add-files")
        file_section.append(_("Find and Replace…"), "win.replace")
        menu.append_section(None, file_section)
        history = Gio.Menu()
        history.append(_("Undo Batch Operations"), "win.undo")
        history.append(_("Redo Batch Operations"), "win.redo")
        menu.append_section(None, history)
        nav_section = Gio.Menu()
        nav_section.append(_("Home Screen"), "win.home")
        menu.append_section(None, nav_section)
        app_section = Gio.Menu()
        app_section.append(_("Preferences…"), "win.preferences")
        app_section.append(_("Keyboard Shortcuts"), "win.show-help-overlay")
        app_section.append(_("About Gsub"), "win.about")
        menu.append_section(None, app_section)
        return menu

    def _create_editor_menu(self):
        """Create the primary menu for the editor view."""
        menu = Gio.Menu()

        file_section = Gio.Menu()
        file_section.append(_("New Subtitle"), "win.new")
        new_format_menu = Gio.Menu()
        new_format_menu.append(_("New SRT Subtitle"), "win.new-srt")
        new_format_menu.append(_("New ASS Subtitle"), "win.new-ass")
        new_format_menu.append(_("New SSA Subtitle"), "win.new-ssa")
        new_format_menu.append(_("New WebVTT Subtitle"), "win.new-vtt")
        file_section.append_submenu(_("New Format"), new_format_menu)
        file_section.append(_("Open Subtitle…"), "win.open")
        self._recent_menu = Gio.Menu()
        file_section.append_submenu(_("Recent Files"), self._recent_menu)
        file_section.append(_("Save As…"), "win.save-as")
        file_section.append(_("Export Translated Copy…"), "win.export-translated")
        encoding_menu = Gio.Menu()
        encoding_menu.append(_("Reopen with Encoding…"), "win.reopen-encoding")
        encoding_menu.append(_("Export with Encoding…"), "win.export-encoding")
        file_section.append_submenu(_("Encoding"), encoding_menu)
        convert_menu = Gio.Menu()
        convert_menu.append(_("Convert to SRT"), "win.convert-to-srt")
        convert_menu.append(_("Convert to ASS"), "win.convert-to-ass")
        convert_menu.append(_("Convert to WebVTT"), "win.convert-to-vtt")
        file_section.append_submenu(_("Convert Format"), convert_menu)
        menu.append_section(None, file_section)

        video_section = Gio.Menu()
        video_section.append(_("Open Video…"), "win.open-video")
        menu.append_section(None, video_section)

        edit_section = Gio.Menu()
        edit_section.append(_("Find and Replace…"), "win.replace")
        edit_section.append(_("Quality Check…"), "win.quality-check")
        edit_section.append(_("Translate Subtitles…"), "win.translate")
        edit_section.append(_("Show Original Reference"), "win.toggle-reference")
        menu.append_section(None, edit_section)

        navigation = Gio.Menu()
        navigation.append(_("Batch"), "win.batch")
        navigation.append(_("Home Screen"), "win.home")
        menu.append_section(None, navigation)

        app_section = Gio.Menu()
        app_section.append(_("Preferences…"), "win.preferences")
        app_section.append(_("Keyboard Shortcuts"), "win.show-help-overlay")
        app_section.append(_("About Gsub"), "win.about")
        menu.append_section(None, app_section)

        return menu

    def _setup_actions(self):
        """Set up window actions. Accels come from gsub.shortcuts."""
        # File actions
        self._create_action("new", self._on_new)
        self._create_action("new-srt", self._on_new_srt)
        self._create_action("new-ass", self._on_new_ass)
        self._create_action("new-ssa", self._on_new_ssa)
        self._create_action("new-vtt", self._on_new_vtt)
        self._create_action("open", self._on_open)
        self._create_action("save", self._on_save)
        self._create_action("save-as", self._on_save_as)
        self._create_action("export-translated", self._on_export_translated)
        self._create_action("reopen-encoding", self._on_reopen_encoding)
        self._create_action("export-encoding", self._on_export_encoding)
        self._create_action("convert-to-srt", self._on_convert_to_srt)
        self._create_action("convert-to-ass", self._on_convert_to_ass)
        self._create_action("convert-to-vtt", self._on_convert_to_vtt)
        self._create_action("batch-add-files", lambda _a, _p: self._on_batch_add_files())

        recent_action = Gio.SimpleAction.new(
            "open-recent", GLib.VariantType.new("s"))
        recent_action.connect("activate", self._on_open_recent_action)
        self.add_action(recent_action)
        self._actions["open-recent"] = recent_action
        self._create_action("clear-recent", self._on_clear_recent_requested)

        # Video actions
        self._create_action("open-video", self._on_open_video)
        self._create_action("go-to-time", self._on_go_to_time)
        self._create_action("play-pause", self._on_play_pause)
        self._create_action("toggle-video", self._on_toggle_video)
        self._create_action("select-tracks", self._on_select_tracks)
        self._create_action("set-start-here", self._on_set_start_here)
        self._create_action("set-end-here", self._on_set_end_here)
        self._create_action("play-cue", self._on_play_cue)
        self._create_action("loop-cue", self._on_loop_cue)
        self._create_action("create-cue-at-playhead", self._on_create_cue_at_playhead)

        # Precise video navigation (see the shortcuts table for accels).
        self._create_action("seek-nudge-back", self._on_seek_nudge_back)
        self._create_action("seek-nudge-forward", self._on_seek_nudge_forward)
        self._create_action("seek-nudge-back-large", self._on_seek_nudge_back_large)
        self._create_action("seek-nudge-forward-large", self._on_seek_nudge_forward_large)
        self._create_action("frame-step", self._on_frame_step)
        self._create_action("frame-back-step", self._on_frame_back_step)
        self._create_action("seek-to-selection", self._on_seek_to_selection)

        # Navigation & app actions
        self._create_action("home", self._on_home)
        self._create_action("batch", self._on_batch)
        self._create_action("find", self._on_find)
        self._create_action("replace", self._on_replace)
        self._create_action("quality-check", self._on_quality_check)
        self._create_action("translate", self._on_translate)
        self._create_action("translate-selected", self._on_translate_selected)
        self._create_action("load-reference-subtitle", self._on_load_reference_subtitle)
        toggle_ref_action = Gio.SimpleAction.new_stateful(
            "toggle-reference",
            None,
            GLib.Variant.new_boolean(False),
        )
        toggle_ref_action.connect("change-state", self._on_toggle_reference_change_state)
        self.add_action(toggle_ref_action)
        self._actions["toggle-reference"] = toggle_ref_action
        toggle_ref_shortcuts = accels_for_action("win.toggle-reference")
        if toggle_ref_shortcuts:
            self.get_application().set_accels_for_action(
                "win.toggle-reference", toggle_ref_shortcuts
            )
        self._create_action("clear-reference", self._on_clear_reference)
        self._create_action("preferences", self._on_preferences)

        # Edit actions
        self._create_action("undo", self._on_undo)
        self._create_action("redo", self._on_redo)
        self._create_action("add-entry", self._on_add_entry)
        self._create_action("remove-entry", self._on_remove_entry)
        self._create_action("duplicate-entry", self._on_duplicate_entry)
        self._create_action("split-entry", self._on_split_entry)
        self._create_action("merge-entries", self._on_merge_entries)
        self._create_action("rebalance-text", self._on_rebalance_text)
        self._create_action("move-up", self._on_move_up)
        self._create_action("move-down", self._on_move_down)
        self._create_action("insert-above", self._on_insert_above)
        self._create_action("insert-below", self._on_insert_below)
        self._create_action("time-shift", self._on_time_shift)
        self._create_action("scale-timing", self._on_scale_timing)
        self._create_action("resolve-overlaps", self._on_resolve_overlaps)
        self._create_action("enforce-min-gap", self._on_enforce_min_gap)
        self._create_action("snap-to-next", self._on_snap_to_next)
        self._create_action(
            "transform-case-upper",
            lambda _a, _p: self._apply_transform_text("upper"),
        )
        self._create_action(
            "transform-case-lower",
            lambda _a, _p: self._apply_transform_text("lower"),
        )
        self._create_action(
            "transform-case-title",
            lambda _a, _p: self._apply_transform_text("title"),
        )
        self._create_action(
            "transform-case-sentence",
            lambda _a, _p: self._apply_transform_text("sentence"),
        )
        self._create_action(
            "strip-tags",
            lambda _a, _p: self._apply_transform_text("strip_tags"),
        )
        self._create_action(
            "strip-sdh",
            lambda _a, _p: self._apply_transform_text("strip_sdh"),
        )
        self._create_action(
            "fix-rtl-punctuation",
            lambda _a, _p: self._apply_transform_text("fix_rtl_punctuation"),
        )
        self._create_action(
            "wrap-rtl",
            lambda _a, _p: self._apply_transform_text("wrap_rtl"),
        )
        self._create_action(
            "wrap-ltr",
            lambda _a, _p: self._apply_transform_text("wrap_ltr"),
        )
        self._create_action(
            "strip-bidi",
            lambda _a, _p: self._apply_transform_text("strip_bidi"),
        )
        self._create_action("ass-info", self._on_ass_info_styles)
        self._create_action("ass-styles", self._on_ass_styles)
        self._create_action("bulk-apply-style", self._on_bulk_apply_style)
        self._create_action("batch-style-props", self._on_batch_style_props)
        self._create_action("sort-by-time", self._on_sort_by_time)

        # Help actions
        self._create_action("about", self._on_about)
        self._create_action("show-help-overlay", self._on_show_shortcuts)

    def _create_action(self, name: str, callback, shortcuts=None):
        """Create and register an action."""
        action = Gio.SimpleAction.new(name, None)
        action.connect("activate", callback)
        self.add_action(action)

        # Keep references so we can enable/disable format-specific actions.
        if not hasattr(self, '_actions'):
            self._actions = {}
        self._actions[name] = action

        # Look up accels in the shortcuts table unless overridden explicitly;
        # actions absent from the table get no accel.
        if shortcuts is None:
            shortcuts = accels_for_action(f"win.{name}")
        if shortcuts:
            self.get_application().set_accels_for_action(f"win.{name}", shortcuts)

    def _setup_window_key_controller(self):
        """Dispatch window-handled keys across capture and bubble phases.

        Registering plain keys (space, arrows, period, comma, Delete) as
        application accels would steal text input. Conversely, handling
        playback transport keys solely in bubble phase lets Buttons,
        MenuButtons (re-opening menus!), and Gtk.ListView rows swallow Space
        and Left/Right before the window sees them.

        Playback/seek/scale keys therefore run in CAPTURE phase on the window
        when in Editor view with a video loaded — strictly yielding to editable
        widgets, sliders (for arrows/+/-), open popovers/menus, and open
        Adw.Dialogs. Delete stays in BUBBLE phase (with dialog/popover/editable
        guards) so text widgets delete characters first.
        """
        self._window_keys = _window_key_table(window_key_entries())

        capture_controller = Gtk.EventControllerKey()
        capture_controller.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        capture_controller.connect("key-pressed", self._on_window_key_capture)
        self.add_controller(capture_controller)

        key_controller = Gtk.EventControllerKey()
        key_controller.set_propagation_phase(Gtk.PropagationPhase.BUBBLE)
        key_controller.connect("key-pressed", self._on_window_key_pressed)
        self.add_controller(key_controller)

    def _has_open_dialog_or_popover(self, focus=None) -> bool:
        """Return True when a modal Adw.Dialog or any popover/menu is open."""
        if self.get_visible_dialog() is not None:
            return True
        if focus is None:
            focus = self.get_focus()
        if focus is not None and _has_ancestor(focus, (Gtk.Popover, Adw.Dialog)):
            return True

        for attr in ("menu_button", "styles_button", "tools_button", "new_fmt_button"):
            btn = getattr(self, attr, None)
            if btn is not None and hasattr(btn, "get_active") and btn.get_active():
                return True

        for container_attr, pop_attr in (
            ("subtitle_list", "context_popover"),
            ("batch_file_list", "context_popover"),
            ("video_player", "timestamp_popover"),
        ):
            container = getattr(self, container_attr, None)
            pop = getattr(container, pop_attr, None) if container is not None else None
            if pop is not None and hasattr(pop, "get_visible") and pop.get_visible():
                return True

        player = getattr(self, "video_player", None)
        if player is not None:
            for btn_attr in ("time_button", "cue_controls_button", "options_button"):
                btn = getattr(player, btn_attr, None)
                if btn is not None and hasattr(btn, "get_active") and btn.get_active():
                    return True

        editor = getattr(self, "editor_panel", None)
        if editor is not None:
            add_btn = getattr(editor, "add_tag_button", None)
            if add_btn is not None and hasattr(add_btn, "get_active") and add_btn.get_active():
                return True
            for group in getattr(editor, "_tag_groups", ()):
                g_btn = getattr(group, "add_button", None)
                if g_btn is not None and hasattr(g_btn, "get_active") and g_btn.get_active():
                    return True

        return False

    def _on_window_key_capture(self, controller, keyval, keycode, state):
        """Capture-phase handler for Editor video transport and subtitle-size keys."""
        if (
            self.current_view != "editor"
            or self.content_stack.get_visible_child_name() != "main"
            or not self.current_video_file
        ):
            return False

        focus = self.get_focus()
        if self._has_open_dialog_or_popover(focus):
            return False
        if _is_editable_focus(focus):
            return False

        action_name = _window_key_lookup(self._window_keys, keyval, state)
        if action_name in _CAPTURE_VIDEO_ACTIONS:
            if action_name in _ARROW_SEEK_ACTIONS and _has_ancestor(focus, Gtk.Scale):
                return False
            action = self.lookup_action(action_name.split(".", 1)[1])
            if action is None or not action.get_enabled():
                return False
            action.activate(None)
            return True

        # Subtitle size keys (+ / = / - / 0 and keypad equivalents) work from
        # anywhere in Editor when a video is loaded (video_area and timeline
        # are non-focusable, so the player's own controller rarely sees them).
        if not _has_ancestor(focus, Gtk.Scale):
            scale_handler = getattr(self.video_player, "handle_subtitle_scale_key", None)
            if callable(scale_handler) and scale_handler(keyval, state):
                return True

        return False

    def _on_window_key_pressed(self, controller, keyval, keycode, state):
        """Activate the action matching a window-handled key, if any.

        Returns True (stopping propagation) only when a window key matched
        and its action is enabled; otherwise the event continues to other
        handlers.
        """
        focus = self.get_focus()
        if self._has_open_dialog_or_popover(focus):
            return False
        if _is_editable_focus(focus):
            return False

        # Batch view fallback: allow Delete / Ctrl+Shift+Delete even when focus
        # is outside BatchFileList.list_view (e.g. BatchOperationsPanel/header).
        if (
            self.current_view == "batch"
            and self.content_stack.get_visible_child_name() == "main"
            and self.batch_file_list.file_count > 0
            and keyval in (Gdk.KEY_Delete, Gdk.KEY_KP_Delete)
        ):
            mods = int(state) & int(Gtk.accelerator_get_default_mod_mask())
            if mods == int(Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK):
                self.batch_file_list._request_clear_all()
                return True
            if mods == 0:
                self.batch_file_list.remove_selected()
                return True

        action_name = _window_key_lookup(self._window_keys, keyval, state)
        if action_name is None:
            return False
        action = self.lookup_action(action_name.split(".", 1)[1])
        if action is None or not action.get_enabled():
            return False
        action.activate(None)
        return True

    def _on_visible_dialog_changed(self, _window, _pspec):
        """Disable/restore window actions while an Adw.Dialog is open.

        Adw.Dialog lives inside AdwDialogHost under the ApplicationWindow, so
        capture-phase application accelerators (like Ctrl+Z) would otherwise
        activate main-window actions behind the modal dialog.
        """
        self._update_document_actions()
        self._update_undo_redo_buttons()

    def _update_title(self):
        """Update window title based on current file."""
        if self.current_view == "home":
            self.title_widget.set_title("Gsub")
            self.title_widget.set_subtitle("")
        elif self.current_file:
            filename = os.path.basename(self.current_file)
            self.title_widget.set_title(filename)
            if self.document and self.document.modified:
                self.title_widget.set_subtitle(_("Modified"))
            else:
                self.title_widget.set_subtitle("")
        else:
            self.title_widget.set_title("Gsub")
            self.title_widget.set_subtitle("")

        self._update_file_label()

    def _update_status(self):
        """Update status bar."""
        if self.document:
            count = len(self.document.entries)
            format_name = self.document.format.value.upper()
            self.status_bar.set_text(
                _("%(count)d subtitles • %(format)s format")
                % {"count": count, "format": format_name}
            )
        else:
            self.status_bar.set_text(_("No file loaded"))
        self._update_list_header()

    def _update_list_header(self):
        """Show the list header and entry count only while a document is open."""
        has_doc = self.document is not None
        self.list_header.set_visible(has_doc)
        if has_doc:
            self.list_count_label.set_text(f"({len(self.document.entries)})")

    def _update_file_label(self):
        """Show the document name (and modified state) in the bottom bar."""
        if self.current_view != "editor" or self.document is None:
            self.file_label.set_visible(False)
            return
        if self.current_file:
            name = os.path.basename(self.current_file)
            self.file_label.set_tooltip_text(self.current_file)
        else:
            name = _("Untitled")
            self.file_label.set_tooltip_text("")
        if self.document.modified:
            name = _("%s • Modified") % name
        self.file_label.set_text(name)
        self.file_label.set_visible(True)

    def _is_translating(self) -> bool:
        """Return True while an editor translation worker is actively running."""
        return bool(
            getattr(self, "_translation_busy", False)
            or (
                getattr(self, "_translation_panel", None) is not None
                and self._translation_panel.is_running
            )
        )

    def _update_undo_redo_buttons(self):
        """Update undo/redo button sensitivity."""
        translating = self._is_translating()
        self.undo_button.set_sensitive(self.command_manager.can_undo() and not translating)
        self.redo_button.set_sensitive(self.command_manager.can_redo() and not translating)
        self.batch_undo_button.set_sensitive(self.batch_command_manager.can_undo())
        self.batch_redo_button.set_sensitive(self.batch_command_manager.can_redo())
        in_compat = self.content_stack.get_visible_child_name() == "compatibility"
        has_dialog = self.get_visible_dialog() is not None
        blocked = in_compat or has_dialog
        if self.current_view == "batch" and not blocked:
            can_undo = self.batch_command_manager.can_undo()
            can_redo = self.batch_command_manager.can_redo()
        elif self.current_view == "editor" and not blocked and not translating:
            can_undo = self.command_manager.can_undo()
            can_redo = self.command_manager.can_redo()
        else:
            can_undo = False
            can_redo = False
        # The buttons are action-mapped, so their sensitivity follows the
        # action enabled state (which also greys out the menu items and
        # blocks the accels); keep the actions in sync too.
        for name, enabled in (("undo", can_undo), ("redo", can_redo)):
            action = getattr(self, "_actions", {}).get(name)
            if action is not None:
                action.set_enabled(enabled)

    def _document_mutated(self):
        """Refresh everything that depends on document content after a
        mutation (command executed, undone or redone): undo/redo buttons and
        the compatibility issues, so the panel never shows stale results."""
        self._mark_recovery_dirty()
        self._update_undo_redo_buttons()
        if self._reference_visible and not self._has_meaningful_reference():
            self._reference_visible = False
            self._reference_hidden_while_empty = True
            self._sync_editor_reference_card()
        self._maybe_cleanup_untouched_translation_session()
        self._update_document_actions()
        if self._is_heavy_document():
            self._schedule_compat_refresh(delay_ms=400)
        else:
            self._refresh_compat()
        if (
            self._quality_dialog is not None
            and self.review_stack.get_visible_child_name() == "quality"
        ):
            self._quality_dialog.refresh()
        if (
            self._translation_panel is not None
            and self.review_stack.get_visible_child_name() == "translation"
        ):
            self._translation_panel.refresh()
        if self._replace_dialog is not None:
            self._replace_dialog.refresh(navigate=False)
        self._queue_recovery()

    def _update_format_actions(self):
        """Enable/disable ASS-only actions based on current document format."""
        fmt = self.document.format if self.document else None
        is_ass = fmt in (SubtitleFormat.ASS, SubtitleFormat.SSA)
        blocked = (
            self.content_stack.get_visible_child_name() == "compatibility"
            or self.get_visible_dialog() is not None
        )
        in_editor = self.current_view == "editor" and not blocked
        translating = _is_window_translating(self)
        self.styles_button.set_visible(is_ass)

        for name in ("ass-info", "ass-styles", "bulk-apply-style", "batch-style-props"):
            action = getattr(self, '_actions', {}).get(name)
            if action is not None:
                action.set_enabled(bool(in_editor and is_ass and not translating))

    def _update_document_actions(self):
        """Enable/disable view- and document-dependent actions."""
        in_compat = self.content_stack.get_visible_child_name() == "compatibility"
        has_dialog = self.get_visible_dialog() is not None
        blocked = in_compat or has_dialog
        in_editor = self.current_view == "editor" and not blocked
        in_batch = self.current_view == "batch" and not blocked
        has_doc = self.document is not None
        editor_doc = in_editor and has_doc
        entry_count = len(self.document.entries) if has_doc else 0
        player_ready = bool(getattr(self, "video_player", None))

        for name in ("home", "batch", "preferences", "show-help-overlay", "about"):
            action = self._actions.get(name)
            if action is not None:
                action.set_enabled(not has_dialog)

        for name in ("find", "translate", "export-encoding"):
            action = self._actions.get(name)
            if action is not None:
                action.set_enabled(editor_doc)

        translating = self._is_translating()
        editor_editable = editor_doc and not translating
        for name in (
            "quality-check",
            "convert-to-srt",
            "convert-to-ass",
            "convert-to-vtt",
            "add-entry",
            "export-translated",
            "load-reference-subtitle",
        ):
            action = self._actions.get(name)
            if action is not None:
                action.set_enabled(editor_editable)

        self._sync_toggle_reference_action()

        clear_ref_action = self._actions.get("clear-reference")
        if clear_ref_action is not None:
            clear_ref_action.set_enabled(
                editor_editable and self._has_meaningful_reference()
            )

        for name in ("reopen-encoding",):
            action = self._actions.get(name)
            if action is not None:
                action.set_enabled(editor_editable and bool(self.current_file))

        batch_add_action = self._actions.get("batch-add-files")
        if batch_add_action is not None:
            batch_add_action.set_enabled(in_batch)

        for name in ("time-shift", "scale-timing",
                     "transform-case-upper", "transform-case-lower",
                     "transform-case-title", "transform-case-sentence",
                     "strip-tags", "strip-sdh",
                     "fix-rtl-punctuation", "wrap-rtl",
                     "wrap-ltr", "strip-bidi"):
            action = self._actions.get(name)
            if action is not None:
                action.set_enabled(editor_editable and entry_count > 0)

        for name in ("sort-by-time", "resolve-overlaps",
                     "enforce-min-gap", "snap-to-next"):
            action = self._actions.get(name)
            if action is not None:
                action.set_enabled(editor_editable and entry_count >= 2)

        for name in (
            "seek-nudge-back",
            "seek-nudge-forward",
            "seek-nudge-back-large",
            "seek-nudge-forward-large",
            "frame-step",
            "frame-back-step",
            "seek-to-selection",
            "play-pause",
            "select-tracks",
        ):
            action = self._actions.get(name)
            if action is not None:
                action.set_enabled(in_editor and player_ready)

        for name in ("open-video", "toggle-video"):
            action = self._actions.get(name)
            if action is not None:
                action.set_enabled(in_editor)

        # Shared actions routed by active view.
        save_action = self._actions.get("save")
        if save_action is not None:
            if in_editor:
                save_action.set_enabled(has_doc)
            elif in_batch:
                batch_items = self.batch_file_list.get_selected_files()
                save_action.set_enabled(
                    any(item.modified or item.document.modified for item in batch_items)
                )
            else:
                save_action.set_enabled(False)

        save_as_action = self._actions.get("save-as")
        if save_as_action is not None:
            if in_editor:
                save_as_action.set_enabled(has_doc)
            elif in_batch:
                save_as_action.set_enabled(bool(self.batch_file_list.get_selected_files()))
            else:
                save_as_action.set_enabled(False)

        replace_action = self._actions.get("replace")
        if replace_action is not None:
            if in_editor:
                replace_action.set_enabled(has_doc and not translating)
            elif in_batch:
                replace_action.set_enabled(bool(self.batch_file_list.get_selected_files()))
            else:
                replace_action.set_enabled(False)

        open_action = self._actions.get("open")
        if open_action is not None:
            open_action.set_enabled(not blocked)

        for name in ("new", "new-srt", "new-ass", "new-ssa", "new-vtt"):
            action = self._actions.get(name)
            if action is not None:
                action.set_enabled(not blocked)

        self._update_format_actions()
        self._update_selection_actions()

    def _update_selection_actions(self):
        """Enable entry actions that operate on a selected subtitle."""
        blocked = (
            self.content_stack.get_visible_child_name() == "compatibility"
            or self.get_visible_dialog() is not None
        )
        in_editor = self.current_view == "editor" and not blocked
        in_batch = self.current_view == "batch" and not blocked
        has_doc = self.document is not None
        editor_doc = in_editor and has_doc
        translating = self._is_translating()
        editor_editable = editor_doc and not translating
        positions = (
            self.subtitle_list.get_selected_positions()
            if editor_doc else []
        )
        has_selection = bool(positions) and not translating
        entry_count = len(self.document.entries) if has_doc else 0

        for name in ("remove-entry", "duplicate-entry", "translate-selected"):
            action = self._actions.get(name)
            if action is not None:
                action.set_enabled(has_selection)

        contiguous = (len(positions) >= 2
                      and max(positions) - min(positions) + 1 == len(positions)
                      and not translating)
        can_move_up = bool(positions) and min(positions) > 0 and not translating
        can_move_down = bool(positions) and max(positions) < entry_count - 1 and not translating
        for name, enabled in (("split-entry", len(positions) == 1 and not translating),
                              ("merge-entries", contiguous),
                              ("rebalance-text", has_selection),
                              ("insert-above", len(positions) == 1 and not translating),
                              ("insert-below", len(positions) == 1 and not translating),
                              ("move-up", can_move_up),
                              ("move-down", can_move_down)):
            action = self._actions.get(name)
            if action is not None:
                action.set_enabled(enabled)

        can_time_cue = editor_doc and bool(self.current_video_file) and len(positions) == 1
        for name in ("set-start-here", "set-end-here"):
            action = self._actions.get(name)
            if action is not None:
                action.set_enabled(can_time_cue and not translating)
        for name in ("play-cue", "loop-cue"):
            action = self._actions.get(name)
            if action is not None:
                action.set_enabled(can_time_cue)

        create_cue_action = self._actions.get("create-cue-at-playhead")
        if create_cue_action is not None:
            create_cue_action.set_enabled(editor_editable and bool(self.current_video_file))

        action = self._actions.get("go-to-time")
        if action is not None:
            action.set_enabled((in_editor or in_batch) and bool(self.current_video_file))

        self._sync_toggle_reference_action()

    # Window state lives in ~/.config/gsub/config.json. Releases before the
    # package rename stored it under ~/.config/subtitle-editor/; that legacy
    # directory remains as a read-only fallback so existing state migrates
    # silently the first time the config is saved.
    _LEGACY_CONFIG_DIR_NAME = "subtitle-editor"

    def _get_config_dir(self):
        """Get the config directory path."""
        config_dir = os.path.join(GLib.get_user_config_dir(), "gsub")
        os.makedirs(config_dir, exist_ok=True)
        return config_dir

    def _load_config(self) -> dict:
        """Load the full config from the config file.

        Falls back to the legacy config directory (pre-rename) when no config
        file exists in the current one; the next _save_config() then writes
        the merged state to the current directory.
        """
        config_dir = self._get_config_dir()
        config_file = os.path.join(config_dir, "config.json")
        if not os.path.exists(config_file):
            legacy_file = os.path.join(
                os.path.dirname(config_dir),
                self._LEGACY_CONFIG_DIR_NAME,
                "config.json",
            )
            if os.path.exists(legacy_file):
                config_file = legacy_file
        try:
            with open(config_file) as f:
                return json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def _save_config(self, config: dict):
        """Atomically save the full config to the config file."""
        config_dir = self._get_config_dir()
        config_file = os.path.join(config_dir, "config.json")
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=config_dir,
                prefix=".config.",
                suffix=".tmp",
                delete=False,
            ) as f:
                tmp_path = f.name
                json.dump(config, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, config_file)
            tmp_path = None
        except Exception as e:
            logger.warning(f"Failed to save config: {e}")
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def _save_last_directory(self, directory: str):
        """Save the last opened directory to config file."""
        self.last_directory = directory
        config = self._load_config()
        config["last_directory"] = directory
        self._save_config(config)

    def _save_window_state(self):
        """Save window state before closing."""
        config = self._load_config()
        config["last_directory"] = self.last_directory
        config["window_maximized"] = self.is_maximized()
        if not self.is_maximized():
            config["window_width"] = self.get_width()
            config["window_height"] = self.get_height()
        if getattr(self, "paned", None) is not None:
            config["list_pane_position"] = self.paned.get_position()
        self._save_config(config)

    def _show_toast(self, message: str):
        """Show a toast notification."""
        # Escape any special characters for Pango markup (especially & which appears in filenames)
        safe_message = html.escape(message)
        toast = Adw.Toast.new(safe_message)
        toast.set_timeout(2)
        self.toast_overlay.add_toast(toast)
    
    def _show_banner(self, message: str, button_label: str = None, button_action: callable = None):
        """Show a banner notification for important messages."""
        self.banner.set_title(message)
        if button_label and button_action:
            self.banner.set_button_label(button_label)
            # Store the action to call when clicked
            if hasattr(self, '_banner_action_handler'):
                self.banner.disconnect(self._banner_action_handler)
            self._banner_action_handler = self.banner.connect('button-clicked', lambda b: button_action())
        else:
            self.banner.set_button_label("")
        self.banner.set_revealed(True)
    
    def _hide_banner(self):
        """Hide the banner notification."""
        self.banner.set_revealed(False)

    def _navigate_to_editor(self):
        """Switch to the editor view.

        No file dialog is opened automatically: the home screen's "Start"
        button just reveals the editor, whose header already offers New/Open
        (and the empty state provides buttons when no document is loaded).
        """
        self.current_view = "editor"
        self.view_stack.set_visible_child_name("editor")
        self.content_stack.set_visible_child_name("main")
        self._update_compat_button()
        self._update_header_bar()
        self._update_bottom_bar()
        self._update_title()
        self._update_status()
        self._update_document_actions()

    def _navigate_to_batch(self):
        """Switch to the batch operations view."""
        self.current_view = "batch"
        self.view_stack.set_visible_child_name("batch")
        self.content_stack.set_visible_child_name("main")
        self.title_widget.set_title(_("Batch Operations"))
        self.title_widget.set_subtitle("")
        self._update_header_bar()
        self._update_bottom_bar()
        self._update_document_actions()

    def _navigate_to_home(self):
        """Return to the home screen."""
        self.current_view = "home"
        self.content_stack.set_visible_child_name("home")
        self._update_compat_button()
        self._update_header_bar()
        self._update_bottom_bar()
        self._update_title()
        self._update_document_actions()

    def _on_home(self, _action, _param):
        """Navigate back to the Home screen."""
        self._navigate_to_home()

    def _on_preferences(self, _action, _param):
        """Open the application Preferences dialog."""
        self._open_preferences()

    @staticmethod
    def _select_preferences_translation_provider(
        dialog, translation_provider: str | None
    ) -> None:
        """Silently select ``translation_provider`` in PreferencesDialog without persisting."""
        if not translation_provider or translation_provider not in PROVIDER_ORDER:
            return
        if hasattr(dialog, "select_translation_provider"):
            dialog.select_translation_provider(translation_provider, emit=False)
            return
        idx = PROVIDER_ORDER.index(translation_provider)
        prev_loading = getattr(dialog, "_loading", False)
        dialog._loading = True
        try:
            if dialog.translation_provider_row.get_selected() != idx:
                dialog.translation_provider_row.set_selected(idx)
            if hasattr(dialog, "_update_translation_provider_ui"):
                dialog._update_translation_provider_ui(translation_provider)
            if hasattr(dialog, "_load_api_key_for_provider"):
                dialog._load_api_key_for_provider(translation_provider)
            if hasattr(dialog, "_reset_test_connection_ui"):
                dialog._reset_test_connection_ui()
        finally:
            dialog._loading = prev_loading

    def _open_preferences(
        self,
        initial_page: str | None = None,
        *,
        translation_provider: str | None = None,
    ):
        """Open PreferencesDialog, optionally navigating directly to ``initial_page``."""
        existing = getattr(self, "_preferences_dialog", None)
        if existing is not None:
            if (
                initial_page
                and initial_page in PREFERENCES_PAGE_NAMES
                and hasattr(existing, "set_visible_page_name")
            ):
                existing.set_visible_page_name(initial_page)
            self._select_preferences_translation_provider(
                existing, translation_provider
            )
            return existing

        config_dir = self._get_config_dir()
        prefs = merge_player_conf(load_preferences(config_dir), config_dir)
        self._preferences = prefs
        dialog = PreferencesDialog(
            self,
            preferences=prefs,
            config_dir=config_dir,
            on_change=self._on_preferences_changed,
            secret_store=self._secret_store,
            initial_page=initial_page,
        )
        self._select_preferences_translation_provider(dialog, translation_provider)
        dialog.connect("closed", self._on_preferences_dialog_closed)
        self._preferences_dialog = dialog
        dialog.present(self)
        return dialog

    def _on_preferences_changed(self, updated: AppPreferences):
        """Apply live PreferencesDialog updates while skipping unchanged subsystems."""
        prev = self._preferences
        self._preferences = updated

        translation_panel = getattr(self, "_translation_panel", None)
        if translation_panel is not None and hasattr(translation_panel, "set_settings"):
            translation_panel.set_settings(updated.translation_settings)
        batch_dialog = getattr(self, "_batch_translate_dialog", None)
        if batch_dialog is not None:
            if hasattr(batch_dialog, "update_settings"):
                batch_dialog.update_settings(updated.translation_settings)
            elif hasattr(batch_dialog, "refresh_api_key_status"):
                batch_dialog.refresh_api_key_status()

        if prev.color_scheme != updated.color_scheme:
            apply_color_scheme(updated.color_scheme)
        if (
            prev.autosave_recovery_enabled != updated.autosave_recovery_enabled
            or prev.autosave_interval_seconds != updated.autosave_interval_seconds
        ):
            if hasattr(self, "_update_recovery_timer"):
                self._update_recovery_timer()
        if (
            prev.quality_settings != updated.quality_settings
            or prev.highlight_quality_issues_live != updated.highlight_quality_issues_live
        ):
            if hasattr(self.editor_panel, "set_quality_settings"):
                self.editor_panel.set_quality_settings(
                    updated.quality_settings,
                    highlight_live=updated.highlight_quality_issues_live,
                )
            quality_dialog = getattr(self, "_quality_dialog", None)
            if quality_dialog is not None and hasattr(quality_dialog, "set_settings"):
                quality_dialog.set_settings(updated.quality_settings)
        if (
            prev.spellcheck_enabled != updated.spellcheck_enabled
            or prev.spellcheck_language != updated.spellcheck_language
        ):
            if hasattr(self.editor_panel, "set_spellcheck_settings"):
                self.editor_panel.set_spellcheck_settings(
                    enabled=updated.spellcheck_enabled,
                    language=updated.spellcheck_language,
                    config_dir=self._get_config_dir(),
                )
        if prev.waveform_cache_max_mb != updated.waveform_cache_max_mb:
            if hasattr(self.video_player, "set_waveform_cache_max_mb"):
                self.video_player.set_waveform_cache_max_mb(
                    updated.waveform_cache_max_mb
                )
        if (
            prev.timeline_snap_enabled != updated.timeline_snap_enabled
            or prev.timeline_auto_follow != updated.timeline_auto_follow
        ):
            if hasattr(self.video_player, "set_timeline_preferences"):
                self.video_player.set_timeline_preferences(
                    snap_enabled=updated.timeline_snap_enabled,
                    auto_follow=updated.timeline_auto_follow,
                )
        if (
            prev.default_volume != updated.default_volume
            or prev.player_muted != updated.player_muted
        ):
            if hasattr(self.video_player, "set_volume"):
                self.video_player.set_volume(
                    updated.default_volume, updated.player_muted
                )
        if prev.default_waveform_enabled != updated.default_waveform_enabled:
            if hasattr(self.video_player, "set_waveform_enabled"):
                self.video_player.set_waveform_enabled(updated.default_waveform_enabled)
        if prev.subtitle_scale != updated.subtitle_scale:
            if hasattr(self.video_player, "set_subtitle_scale"):
                self.video_player.set_subtitle_scale(updated.subtitle_scale)
        if (
            prev.playback_speed != updated.playback_speed
            or prev.cue_pre_roll_ms != updated.cue_pre_roll_ms
            or prev.cue_post_roll_ms != updated.cue_post_roll_ms
        ):
            if hasattr(self.video_player, "set_playback_settings"):
                self.video_player.set_playback_settings(
                    PlaybackSettings(
                        speed=updated.playback_speed,
                        pre_roll_ms=updated.cue_pre_roll_ms,
                        post_roll_ms=updated.cue_post_roll_ms,
                    )
                )
        if prev.recent_files_limit != updated.recent_files_limit:
            self._refresh_recent_files()

    def _on_preferences_dialog_closed(self, dialog):
        """Sync translation widgets when PreferencesDialog closes (e.g. API key updates)."""
        if getattr(self, "_preferences_dialog", None) is dialog:
            self._preferences_dialog = None
        translation_panel = getattr(self, "_translation_panel", None)
        if translation_panel is not None:
            translation_panel.set_settings(self._preferences.translation_settings)
        batch_dialog = getattr(self, "_batch_translate_dialog", None)
        if batch_dialog is not None and hasattr(batch_dialog, "refresh_api_key_status"):
            batch_dialog.refresh_api_key_status()

    def _apply_preferences(self, prefs: AppPreferences, *, sync_player_prefs: bool = True):
        """Apply updated AppPreferences live across all active components."""
        self._preferences = prefs
        apply_color_scheme(prefs.color_scheme)
        if hasattr(self, "_update_recovery_timer"):
            self._update_recovery_timer()
        if hasattr(self.editor_panel, "set_quality_settings"):
            self.editor_panel.set_quality_settings(
                prefs.quality_settings,
                highlight_live=prefs.highlight_quality_issues_live,
            )
        if hasattr(self.editor_panel, "set_spellcheck_settings"):
            self.editor_panel.set_spellcheck_settings(
                enabled=prefs.spellcheck_enabled,
                language=prefs.spellcheck_language,
                config_dir=self._get_config_dir(),
            )
        quality_dialog = getattr(self, "_quality_dialog", None)
        if quality_dialog is not None and hasattr(quality_dialog, "set_settings"):
            quality_dialog.set_settings(prefs.quality_settings)
        translation_panel = getattr(self, "_translation_panel", None)
        if translation_panel is not None and hasattr(translation_panel, "set_settings"):
            translation_panel.set_settings(prefs.translation_settings)
        batch_dialog = getattr(self, "_batch_translate_dialog", None)
        if batch_dialog is not None:
            if hasattr(batch_dialog, "update_settings"):
                batch_dialog.update_settings(prefs.translation_settings)
            elif hasattr(batch_dialog, "refresh_api_key_status"):
                batch_dialog.refresh_api_key_status()
        if hasattr(self.video_player, "set_waveform_cache_max_mb"):
            self.video_player.set_waveform_cache_max_mb(prefs.waveform_cache_max_mb)
        if hasattr(self.video_player, "set_timeline_preferences"):
            self.video_player.set_timeline_preferences(
                snap_enabled=prefs.timeline_snap_enabled,
                auto_follow=prefs.timeline_auto_follow,
            )
        if sync_player_prefs:
            if hasattr(self.video_player, "set_volume"):
                self.video_player.set_volume(prefs.default_volume, prefs.player_muted)
            if hasattr(self.video_player, "set_waveform_enabled"):
                self.video_player.set_waveform_enabled(prefs.default_waveform_enabled)
            if hasattr(self.video_player, "set_subtitle_scale"):
                self.video_player.set_subtitle_scale(prefs.subtitle_scale)
            if hasattr(self.video_player, "set_playback_settings"):
                self.video_player.set_playback_settings(
                    PlaybackSettings(
                        speed=prefs.playback_speed,
                        pre_roll_ms=prefs.cue_pre_roll_ms,
                        post_roll_ms=prefs.cue_post_roll_ms,
                    )
                )
        self._refresh_recent_files()

    def _record_recent_file(self, path: str, kind: str):
        """Persist a recently opened/saved path and refresh menus/home."""
        if not path:
            return
        add_recent_file(
            path,
            kind=kind,
            limit=self._preferences.recent_files_limit,
            config_dir=self._get_config_dir(),
        )
        self._refresh_recent_files()

    def _refresh_recent_files(self):
        """Sync the Home Screen and Editor Recent Files submenu."""
        items = get_recent_files(
            limit=self._preferences.recent_files_limit,
            config_dir=self._get_config_dir(),
        )
        if hasattr(self, "home_screen") and hasattr(self.home_screen, "set_recent_files"):
            self.home_screen.set_recent_files(items)

        recent_menu = getattr(self, "_recent_menu", None)
        if recent_menu is not None:
            recent_menu.remove_all()
            if items:
                files_section = Gio.Menu()
                for entry in items:
                    path = entry.get("path", "")
                    kind = entry.get("kind", "subtitle")
                    if not path:
                        continue
                    label = _format_recent_menu_label(path).replace("_", "__")
                    item = Gio.MenuItem.new(label, None)
                    item.set_action_and_target_value(
                        "win.open-recent",
                        GLib.Variant.new_string(f"{kind}\n{path}"),
                    )
                    files_section.append_item(item)
                recent_menu.append_section(None, files_section)
                clear_section = Gio.Menu()
                clear_section.append(_("Clear Recent Files"), "win.clear-recent")
                recent_menu.append_section(None, clear_section)
            else:
                empty_item = Gio.MenuItem.new(_("No Recent Files"), None)
                recent_menu.append_item(empty_item)

    def _on_recent_file_activated(self, _widget, path: str, kind: str):
        """Open a recent subtitle or video path triggered from Home or menu."""
        if not path or not os.path.exists(path):
            self._show_toast(_("File not found: %s") % os.path.basename(path or ""))
            return
        if kind == "video":
            self._navigate_to_editor()
            self.load_video_path(path)
        else:
            self.open_file(Gio.File.new_for_path(path))

    def _on_open_recent_action(self, _action, param):
        """Handle win.open-recent(variant) menu activation."""
        payload = param.get_string() if param is not None else ""
        if not payload:
            return
        if "\n" in payload:
            kind, path = payload.split("\n", 1)
        else:
            path = payload
            kind = "video" if self._is_video_file(Gio.File.new_for_path(path)) else "subtitle"
        self._on_recent_file_activated(None, path, kind)

    def _on_clear_recent_requested(self, *_args):
        """Clear persisted recent files and refresh UI."""
        clear_recent_files(config_dir=self._get_config_dir())
        self._refresh_recent_files()

    def _on_home_files_drop(self, target, value, x, y):
        """Route files dropped on Home screen into editor or batch mode."""
        files = value.get_files() if value is not None else []
        videos, subtitles = self._partition_files(files)
        if len(subtitles) > 1 and not videos:
            self.open_batch_files(subtitles)
            return True
        if subtitles and videos:
            video = videos[0]
            self.open_file(
                subtitles[0],
                on_opened=lambda: self.open_video(video),
            )
        elif subtitles:
            self.open_file(subtitles[0])
        elif videos:
            self.open_video(videos[0])
        return True

    def open_batch_files(self, files):
        """Switch to Batch view and load multiple subtitle Gio.Files."""
        self._navigate_to_batch()
        self._add_batch_files(files)

    def _on_view_switched(self, view_stack, _pspec):
        """Follow the view selected with the header switcher."""
        view = view_stack.get_visible_child_name()
        if view not in ("editor", "batch") or view == self.current_view:
            return
        if view == "editor":
            self._navigate_to_editor()
        else:
            self._navigate_to_batch()

    def _on_compat_toggle(self, _btn):
        """Toggle between the editor and the Compatibility page."""
        self.editor_panel.flush_pending_changes()
        if self.content_stack.get_visible_child_name() == "compatibility":
            self.content_stack.set_visible_child_name("main")
        else:
            self.content_stack.set_visible_child_name("compatibility")
            # Recompute on entering the page so it can never show stale
            # results, whatever path changed the document.
            self._cancel_compat_refresh()
            self._refresh_compat()
        self._update_compat_button()
        self._update_title_area()
        self._update_document_actions()
        self._update_undo_redo_buttons()

    def _update_compat_button(self):
        """Sync the header's compatibility button with the current state.

        Outside the Compatibility page it is an exclamation-mark icon with a
        numeric badge for the issue count; on the page it turns into a back
        button that returns to the editor.
        """
        if self.content_stack.get_visible_child_name() == "compatibility":
            self.compat_icon.set_from_icon_name("go-previous-symbolic")
            self.compat_badge.set_visible(False)
            self.compat_btn.set_tooltip_text(_("Back to Editor"))
            self.compat_btn.set_sensitive(True)
            return

        n = len(getattr(self, "compat_issues", []))
        self.compat_icon.set_from_icon_name("dialog-warning-symbolic")
        self.compat_badge.set_label("9+" if n > 9 else str(n))
        self.compat_badge.set_visible(n > 0)
        self.compat_btn.set_sensitive(self.document is not None)
        self.compat_btn.set_tooltip_text(
            ngettext(
                "Compatibility Checker (%d issue)",
                "Compatibility Checker (%d issues)",
                n,
            ) % n
        )

    def _update_header_bar(self):
        """Update the header bar buttons and menu based on current view."""
        self.header_start_stack.set_visible_child_name(self.current_view)
        self._update_title_area()
        if self.current_view == "home":
            self.menu_button.set_menu_model(self._create_home_menu())
        elif self.current_view == "batch":
            self.menu_button.set_menu_model(self._create_batch_menu())
        else:
            self.menu_button.set_menu_model(self._create_editor_menu())
        self._refresh_recent_files()
        self._update_undo_redo_buttons()

    def _update_title_area(self):
        """Show the view switcher while browsing views, the title otherwise."""
        show_switcher = (
            self.current_view in ("editor", "batch")
            and self.content_stack.get_visible_child_name() == "main"
        )
        self.title_stack.set_visible_child(
            self.view_switcher if show_switcher else self.title_widget
        )

    def _update_bottom_bar(self):
        """Update the bottom bar status based on current view."""
        if self.current_view == "editor":
            self._update_status()
        elif self.current_view == "batch":
            self._update_batch_status()
        else:
            # Home view - just status
            self.status_bar.set_text("")

        self._update_file_label()

    def open_file(self, gfile: Gio.File, on_opened=None):
        """Open a subtitle after protecting the current document's edits."""
        def _load():
            ok = self._open_file_now(gfile)
            if ok and callable(on_opened):
                on_opened()
            return ok

        return self._request_document_replacement(_load)

    def _decode_raw_bytes(
        self, raw_bytes: bytes, encoding: str | None = None
    ) -> tuple[str, str]:
        """Decode ``raw_bytes`` using ``encoding`` or app default preferences."""
        chosen = encoding
        if chosen is None:
            pref_enc = (self._preferences.default_encoding or "auto").strip()
            chosen = None if pref_enc.lower() == "auto" else pref_enc
        if chosen and chosen.lower() != "auto":
            try:
                return chosen, decode_subtitle_text(raw_bytes, encoding=chosen)
            except (UnicodeDecodeError, LookupError):
                pass
        content, detected_enc = detect_subtitle_encoding(raw_bytes)
        return detected_enc, content

    def _open_file_now(
        self,
        gfile: Gio.File,
        encoding: str | None = None,
        record_recent: bool = True,
        update_last_dir: bool = True,
    ):
        """Load a file after its unsaved-changes decision has completed."""
        self.editor_panel.flush_pending_changes()
        try:
            file_path = gfile.get_path() if gfile is not None else None
            if not file_path:
                self._show_error(_("Cannot open file: no local file path"))
                return False

            success, contents, _etag = gfile.load_contents(None)
            if not success:
                self._show_error(_("Failed to load file"))
                return False

            raw_bytes = bytes(contents)
            used_encoding, content = self._decode_raw_bytes(raw_bytes, encoding=encoding)

            # Detect format by extension
            ext = os.path.splitext(file_path)[1].lower()

            document, parse_warnings = parse_subtitle_document(
                content, ext, encoding=used_encoding
            )
            if document is None:
                self._show_error(_("Unsupported file format"))
                return False

            self._close_document_dialogs()
            self._cancel_compat_refresh()
            self.document = document
            self._raw_file_bytes = raw_bytes

            self.document.file_path = file_path
            self.current_file = file_path
            self.command_manager.clear()
            _reset_coalesce(self.command_manager)
            self._update_undo_redo_buttons()

            # Update UI
            self.subtitle_list.set_document(self.document)
            self._reset_playback_highlight()
            self.list_stack.set_visible_child_name("list")
            # Provide ASS/SSA style context for per-entry style selection
            style_names = [s.name for s in (self.document.styles or [])] if self.document else []
            self.editor_panel.set_document_context(self.document.format, style_names)
            self.editor_panel.clear()
            self._update_title()
            self._update_status()
            self._update_format_actions()
            self._update_document_actions()

            # Update video player with subtitle document
            if self.video_player:
                self.video_player.set_document(self.document)

            if update_last_dir:
                self._save_last_directory(os.path.dirname(file_path))
            if record_recent:
                self._record_recent_file(file_path, "subtitle")
            if parse_warnings:
                self._show_toast(
                    _("Fixed %d issue(s) while parsing — review your file")
                    % len(parse_warnings)
                )
            self._show_toast(_("Opened %s") % os.path.basename(file_path))
            self._navigate_to_editor()

            self._mark_recovery_dirty()
            self._refresh_compat_for_load(notify=True)
            self._snapshot_recovery()
            return True

        except Exception as e:
            self._show_error(_("Error opening file: %s") % str(e))
            return False

    def _save_document(
        self,
        file_path: str,
        document=None,
        encoding: str | None = None,
    ):
        """Atomically save, updating the active document only after success."""
        self.editor_panel.flush_pending_changes()
        _reset_coalesce(self.command_manager)
        try:
            document = document if document is not None else self.document
            if document is None:
                return False

            # Serialize based on format
            if document.format == SubtitleFormat.SRT:
                content = SRTParser.serialize(document)
            elif document.format == SubtitleFormat.VTT:
                content = VTTParser.serialize(document)
            else:  # ASS or SSA
                content = ASSParser.serialize(document)

            target_encoding = (
                encoding or getattr(document, "encoding", None) or "utf-8"
            ).strip()
            norm_enc = target_encoding.lower().replace("_", "-")
            used_enc = "utf-8" if norm_enc in ("utf-8", "utf8", "auto", "") else target_encoding
            atomic_write_text(file_path, content, used_enc)

            if document is not self.document:
                self._close_document_dialogs()
                self.document = document
                self.command_manager.clear()
                self.editor_panel.clear()
                self.subtitle_list.set_document(document)
                self._reset_playback_highlight()
                self.editor_panel.set_document_context(
                    document.format, [s.name for s in document.styles]
                )
                self._update_format_actions()
                self._update_status()
                if self.video_player:
                    self.video_player.set_document(document)
                self._document_mutated()

            self.document.modified = False
            self.document.file_path = file_path
            self.document.encoding = used_enc
            self.current_file = file_path
            try:
                self._raw_file_bytes = encode_subtitle_bytes(content, used_enc)
            except LookupError:
                self._raw_file_bytes = content.encode("utf-8", errors="replace")
            self._hide_banner()
            self._update_title()
            self._update_document_actions()
            self._save_last_directory(os.path.dirname(file_path))
            self._record_recent_file(file_path, "subtitle")
            self._show_toast(_("Saved %s") % os.path.basename(file_path))
            self._mark_recovery_dirty()
            self._snapshot_recovery()
            return True

        except Exception as e:
            self._show_error(_("Error saving file: %s") % str(e))
            return False

    def _show_error(self, message: str):
        """Show an error dialog."""
        dialog = Adw.AlertDialog.new(message, None)
        dialog.add_response("ok", _("OK"))
        dialog.set_default_response("ok")
        dialog.set_close_response("ok")
        dialog.present(self)

    # Action callbacks

    def _on_new(self, action, param):
        """Create a new subtitle document in the preferred default format."""
        self._request_document_replacement(self._create_new_document)

    def _on_new_srt(self, _action, _param):
        self._request_document_replacement(
            lambda: self._create_new_document(SubtitleFormat.SRT)
        )

    def _on_new_ass(self, _action, _param):
        self._request_document_replacement(
            lambda: self._create_new_document(SubtitleFormat.ASS)
        )

    def _on_new_ssa(self, _action, _param):
        self._request_document_replacement(
            lambda: self._create_new_document(SubtitleFormat.SSA)
        )

    def _on_new_vtt(self, _action, _param):
        self._request_document_replacement(
            lambda: self._create_new_document(SubtitleFormat.VTT)
        )

    def _on_new_response(self, dialog, response):
        """Handle response to new document save prompt."""
        self._resolve_unsaved_response(response, self._create_new_document)

    def _create_new_document(self, fmt: SubtitleFormat | None = None):
        """Actually create a new document (called after save prompt check)."""
        self.editor_panel.flush_pending_changes()
        self._close_document_dialogs()
        self._cancel_compat_refresh()
        target_fmt = fmt
        if target_fmt is None:
            try:
                target_fmt = SubtitleFormat(self._preferences.default_new_format)
            except ValueError:
                target_fmt = SubtitleFormat.SRT
        self.document = SubtitleDocument(format=target_fmt)
        if target_fmt in (SubtitleFormat.ASS, SubtitleFormat.SSA):
            self.document.metadata["PlayResX"] = str(self._preferences.default_play_res_x)
            self.document.metadata["PlayResY"] = str(self._preferences.default_play_res_y)
            if not self.document.styles:
                self.document.styles.append(
                    ASSStyle(
                        name="Default",
                        fontname=self._preferences.default_font,
                        fontsize=self._preferences.default_fontsize,
                        encoding=-1,
                    )
                )
            else:
                for style in self.document.styles:
                    if style.name == "Default":
                        style.fontname = self._preferences.default_font
                        style.fontsize = self._preferences.default_fontsize
        self.current_file = None
        self._raw_file_bytes = None
        self.command_manager.clear()
        _reset_coalesce(self.command_manager)
        self._update_undo_redo_buttons()
        self.subtitle_list.set_document(self.document)
        self._reset_playback_highlight()
        self.list_stack.set_visible_child_name("list")
        style_names = [s.name for s in (self.document.styles or [])] if self.document else []
        self.editor_panel.set_document_context(self.document.format, style_names)
        self.editor_panel.clear()
        if self.video_player:
            self.video_player.set_document(self.document)
        self._update_title()
        self._update_status()
        self._update_format_actions()
        self._update_document_actions()
        self._hide_banner()
        self._navigate_to_editor()
        self._mark_recovery_dirty()
        self._refresh_compat()
        self._snapshot_recovery()

    def _on_reopen_encoding(self, _action, _param):
        """Re-decode the current subtitle file with a chosen encoding."""
        if self.document is None or not self.current_file:
            return
        self._show_reopen_encoding_dialog()

    def _show_reopen_encoding_dialog(self):
        if self.document is None or not self.current_file:
            return

        def on_confirm(code: str):
            self._request_document_replacement(
                lambda: self._reopen_with_encoding(code)
            )

        dialog = _EncodingPickerDialog(
            self,
            title=_("Reopen with Encoding"),
            subtitle=_("Choose the character encoding used to decode %s")
            % os.path.basename(self.current_file),
            confirm_label=_("Reopen"),
            include_auto=True,
            current_encoding=getattr(self.document, "encoding", "utf-8"),
            on_confirm=on_confirm,
        )
        dialog.present(self)

    def _reopen_with_encoding(self, encoding: str) -> bool:
        """Re-decode disk file (falling back to cached bytes) using ``encoding``."""
        if not self.current_file:
            return False
        raw = None
        try:
            with open(self.current_file, "rb") as stream:
                raw = stream.read()
        except OSError as exc:
            if self._raw_file_bytes is not None:
                raw = self._raw_file_bytes
            else:
                self._show_error(_("Error reopening file: %s") % str(exc))
                return False
        try:
            if encoding == "auto":
                content, used_encoding = detect_subtitle_encoding(raw)
            else:
                used_encoding = encoding
                content = decode_subtitle_text(raw, encoding=encoding)
        except (UnicodeDecodeError, LookupError) as exc:
            self._show_error(_("Failed to decode as %(enc)s: %(err)s") % {
                "enc": encoding, "err": str(exc)
            })
            return False

        ext = os.path.splitext(self.current_file)[1].lower()
        document, parse_warnings = parse_subtitle_document(
            content, ext, encoding=used_encoding
        )
        if document is None:
            self._show_error(_("Unsupported file format"))
            return False

        self._close_document_dialogs()
        self._cancel_compat_refresh()
        self.document = document
        self.document.file_path = self.current_file
        self.document.encoding = used_encoding
        self._raw_file_bytes = raw
        self.command_manager.clear()
        _reset_coalesce(self.command_manager)
        self._update_undo_redo_buttons()
        self.subtitle_list.set_document(self.document)
        self._reset_playback_highlight()
        style_names = [s.name for s in (self.document.styles or [])]
        self.editor_panel.set_document_context(self.document.format, style_names)
        self.editor_panel.clear()
        if self.video_player:
            self.video_player.set_document(self.document)
        self._update_title()
        self._update_status()
        self._update_format_actions()
        self._update_document_actions()
        self._refresh_compat_for_load(notify=False)
        self._mark_recovery_dirty()
        self._snapshot_recovery()
        if parse_warnings:
            self._show_toast(
                _("Fixed %d issue(s) while parsing — review your file")
                % len(parse_warnings)
            )
        else:
            self._show_toast(_("Reopened with %s") % used_encoding)
        return True

    def _on_export_encoding(self, _action, _param):
        """Choose an encoding and save a copy via Save As."""
        if self.document is None:
            return
        dialog = _EncodingPickerDialog(
            self,
            title=_("Export with Encoding"),
            subtitle=_("Choose the character encoding for the exported subtitle file"),
            confirm_label=_("Continue…"),
            include_auto=False,
            current_encoding=getattr(self.document, "encoding", "utf-8"),
            on_confirm=self._export_with_encoding,
        )
        dialog.present(self)

    def _export_with_encoding(self, encoding: str):
        self._on_save_as(None, None, encoding=encoding)

    def _on_open(self, action, param):
        """Show file open dialog (or add batch files when in Batch view)."""
        if self.current_view == "batch":
            self._on_batch_add_files()
            return
        dialog = Gtk.FileDialog()
        dialog.set_title(_("Open Subtitle File"))

        # Set up file filters
        filters = Gio.ListStore.new(Gtk.FileFilter)

        filter_all_subs = Gtk.FileFilter()
        filter_all_subs.set_name(_("All Subtitle Files"))
        filter_all_subs.add_pattern("*.srt")
        filter_all_subs.add_pattern("*.ass")
        filter_all_subs.add_pattern("*.ssa")
        filter_all_subs.add_pattern("*.vtt")
        filters.append(filter_all_subs)

        filter_srt = Gtk.FileFilter()
        filter_srt.set_name(_("SRT Files"))
        filter_srt.add_pattern("*.srt")
        filters.append(filter_srt)

        filter_ass = Gtk.FileFilter()
        filter_ass.set_name(_("ASS/SSA Files"))
        filter_ass.add_pattern("*.ass")
        filter_ass.add_pattern("*.ssa")
        filters.append(filter_ass)

        filter_vtt = Gtk.FileFilter()
        filter_vtt.set_name(_("WebVTT Files"))
        filter_vtt.add_pattern("*.vtt")
        filters.append(filter_vtt)

        dialog.set_filters(filters)
        dialog.set_default_filter(filter_all_subs)

        if self.last_directory:
            dialog.set_initial_folder(Gio.File.new_for_path(self.last_directory))
        dialog.open(self, None, self._on_open_response)

    def _on_open_response(self, dialog, result):
        """Handle file open dialog response."""
        try:
            file = dialog.open_finish(result)
            if file:
                self.open_file(file)
                self._hide_banner()
        except Exception:
            pass  # User cancelled

    def _on_save(self, action, param):
        """Save the current document (or modified batch files in Batch view)."""
        if self.current_view == "batch":
            self._on_batch_save_all()
            return
        if not self.document:
            return

        if self.current_file:
            self._save_document(self.current_file)
        else:
            self._on_save_as(action, param)

    def _on_save_as(self, action, param, on_complete=None, encoding=None):
        """Show save as dialog with format selection."""
        if self.current_view == "batch" and encoding is None and on_complete is None:
            self._on_batch_save_all_as()
            return
        if not self.document or self._save_dialog_pending:
            if on_complete is not None:
                on_complete(False)
            return

        self.editor_panel.flush_pending_changes()
        source_document = self.document
        self._save_dialog_pending = True

        dialog = Gtk.FileDialog()
        dialog.set_title(_("Save Subtitle File"))

        # Set up file filters for different formats
        filters = Gio.ListStore.new(Gtk.FileFilter)

        filter_srt = Gtk.FileFilter()
        filter_srt.set_name(_("SRT Files (*.srt)"))
        filter_srt.add_pattern("*.srt")
        filters.append(filter_srt)

        filter_ass = Gtk.FileFilter()
        filter_ass.set_name(_("ASS Files (*.ass)"))
        filter_ass.add_pattern("*.ass")
        filters.append(filter_ass)

        filter_ssa = Gtk.FileFilter()
        filter_ssa.set_name(_("SSA Files (*.ssa)"))
        filter_ssa.add_pattern("*.ssa")
        filters.append(filter_ssa)

        filter_vtt = Gtk.FileFilter()
        filter_vtt.set_name(_("WebVTT Files (*.vtt)"))
        filter_vtt.add_pattern("*.vtt")
        filters.append(filter_vtt)

        dialog.set_filters(filters)

        # Set default filter based on current format
        if self.document.format == SubtitleFormat.SRT:
            dialog.set_default_filter(filter_srt)
        elif self.document.format == SubtitleFormat.SSA:
            dialog.set_default_filter(filter_ssa)
        elif self.document.format == SubtitleFormat.VTT:
            dialog.set_default_filter(filter_vtt)
        else:
            dialog.set_default_filter(filter_ass)

        # Set initial name
        if self.current_file:
            dialog.set_initial_name(os.path.basename(self.current_file))
        else:
            ext = EXTENSION_FOR_FORMAT.get(self.document.format.value, ".srt")
            dialog.set_initial_name(f"untitled{ext}")

        if self.last_directory:
            dialog.set_initial_folder(Gio.File.new_for_path(self.last_directory))
        dialog.save(
            self,
            None,
            lambda chooser, result: self._on_save_as_response(
                chooser, result, on_complete, source_document, encoding=encoding
            ),
        )

    def _on_save_as_response(
        self,
        dialog,
        result,
        on_complete=None,
        source_document=None,
        encoding=None,
    ):
        """Handle save as dialog response."""
        saved = False
        try:
            file = dialog.save_finish(result)
            if file:
                file_path = file.get_path()
                if not file_path:
                    self._show_error(_("Cannot save subtitles: no local file path"))
                    return
                if source_document is not None and source_document is not self.document:
                    self._show_error(
                        _("The document changed while the save dialog was open. Try Save As again.")
                    )
                    return

                # Check if format conversion is needed based on extension
                ext = os.path.splitext(file_path)[1].lower()
                target_format = None

                if ext == '.srt':
                    target_format = SubtitleFormat.SRT
                elif ext == '.ass':
                    target_format = SubtitleFormat.ASS
                elif ext == '.ssa':
                    target_format = SubtitleFormat.SSA
                elif ext == '.vtt':
                    target_format = SubtitleFormat.VTT

                # Convert format if needed
                document = self.document
                if target_format and target_format != document.format:
                    from gsub.converters import FormatConverter
                    self.editor_panel.flush_pending_changes()
                    document = FormatConverter.convert(document, target_format)
                saved = self._save_document(file_path, document, encoding=encoding)
        except GLib.Error as error:
            # Gtk.DialogError.DISMISSED is the ordinary Cancel path.
            if not error.matches(Gtk.DialogError.quark(), Gtk.DialogError.DISMISSED):
                self._show_error(_("Error saving file: %s") % error.message)
        except Exception as error:
            self._show_error(_("Error saving file: %s") % str(error))
        finally:
            self._save_dialog_pending = False
            if on_complete is not None:
                on_complete(saved)

    def _on_undo(self, action, param):
        """Undo the last action."""
        if self.current_view == "batch":
            desc = self.batch_command_manager.get_undo_description()
            if self.batch_command_manager.undo():
                self._refresh_batch_after_change()
                self._show_toast(_("Undo: %s") % desc)
            return
        self.editor_panel.flush_pending_changes()
        _reset_coalesce(self.command_manager)
        before_texts = (
            {self._entry_session_key(e): e.text for e in self.document.entries}
            if self.document is not None and self._translation_session.is_active
            else None
        )
        # Capture the description before undoing; afterwards it names the next one.
        desc = self.command_manager.get_undo_description()
        if self.command_manager.undo():
            self._reconcile_translation_session_after_history(
                before_texts, from_history=True
            )
            self.subtitle_list.refresh(preserve_selection=True)
            self._update_editor_after_change()
            self._update_title()
            self._update_status()
            self._document_mutated()
            self._refresh_video_preview()
            self._show_toast((_("Undo: %s") % desc) if desc else _("Undo"))

    def _on_redo(self, action, param):
        """Redo the last undone action."""
        if self.current_view == "batch":
            desc = self.batch_command_manager.get_redo_description()
            if self.batch_command_manager.redo():
                self._refresh_batch_after_change()
                self._show_toast(_("Redo: %s") % desc)
            return
        self.editor_panel.flush_pending_changes()
        _reset_coalesce(self.command_manager)
        before_texts = (
            {self._entry_session_key(e): e.text for e in self.document.entries}
            if self.document is not None and self._translation_session.is_active
            else None
        )
        desc = self.command_manager.get_redo_description()
        if self.command_manager.redo():
            self._reconcile_translation_session_after_history(
                before_texts, from_history=True
            )
            self.subtitle_list.refresh(preserve_selection=True)
            self._update_editor_after_change()
            self._update_title()
            self._update_status()
            self._document_mutated()
            self._refresh_video_preview()
            self._show_toast((_("Redo: %s") % desc) if desc else _("Redo"))

    def _update_editor_after_change(self):
        """Update the editor panel after undo/redo or other changes."""
        positions = self.subtitle_list.get_selected_positions()
        if len(positions) > 1:
            if hasattr(self.editor_panel, "set_multi_entries") and self.document:
                entries = [
                    self.document.entries[p]
                    for p in positions
                    if 0 <= p < len(self.document.entries)
                ]
                self.editor_panel.set_multi_entries(entries, positions)
            else:
                self.editor_panel.clear()
            self._sync_editor_reference_card()
            return
        selected_pos = self.subtitle_list.get_selected_position()
        if self.document and 0 <= selected_pos < len(self.document.entries):
            entry = self.document.entries[selected_pos]
            self.editor_panel.set_entry(entry, selected_pos)
        else:
            self.editor_panel.clear()
        self._sync_editor_reference_card()

    def _on_add_entry(self, action, param):
        """Add a new subtitle entry below the selection (or at the end)."""
        if not self.document:
            self._on_new(action, param)
            return

        position = self.subtitle_list.get_selected_position()
        insert_at = position + 1 if position >= 0 else len(self.document.entries)
        self._insert_entry_at(insert_at, _("Subtitle added"))

    def _on_insert_above(self, action, param):
        """Insert a new subtitle entry directly above the selection."""
        if not self.document:
            return
        position = self.subtitle_list.get_selected_position()
        if position < 0:
            return
        self._insert_entry_at(position, _("Subtitle inserted above"))

    def _on_insert_below(self, action, param):
        """Insert a new subtitle entry directly below the selection."""
        if not self.document:
            return
        position = self.subtitle_list.get_selected_position()
        if position < 0:
            return
        self._insert_entry_at(position + 1, _("Subtitle inserted below"))

    def _insert_entry_at(self, position: int, toast: str):
        """Insert a new entry (timing derived from its neighbors) at
        ``position`` and update the list incrementally."""
        self.editor_panel.flush_pending_changes()
        _reset_coalesce(self.command_manager)
        entry = build_new_entry(self.document, position)
        cmd = AddEntryCommand(self.document, entry, position)
        self.command_manager.execute(cmd)

        self.subtitle_list.entries_inserted(position, 1)
        self.subtitle_list.select_entry(position)
        self._update_title()
        self._update_status()
        self._document_mutated()
        self._refresh_video_preview()
        self._show_toast(toast)

    def _on_find(self, action, param):
        """Reveal the subtitle search bar."""
        self._show_subtitle_list()
        self.subtitle_list.set_search_visible(True)

    def _show_subtitle_list(self):
        self.review_stack.set_visible_child_name("subtitles")

    def _close_document_dialogs(self):
        self._cancel_compat_refresh()
        self._reference_visible = False
        self._reference_dismissed_by_user = False
        self._reference_hidden_while_empty = False
        self._navigating_from_translation_panel = False
        if self._translation_panel is not None:
            if hasattr(self._translation_panel, "cancel_and_invalidate"):
                self._translation_panel.cancel_and_invalidate()
            self._translation_panel.set_document(None, None)
            self._translation_panel.close()
            if self._translation_panel.get_parent() is self.translation_container:
                self.translation_container.remove(self._translation_panel)
            self._translation_panel = None
        self._translation_busy = False
        self._translation_session.clear()
        self._translated_text_by_entry.clear()
        if hasattr(self.editor_panel, "set_reference_busy"):
            self.editor_panel.set_reference_busy(False)
        if hasattr(self.editor_panel, "clear_reference"):
            self.editor_panel.clear_reference()
        for attr in ("_quality_dialog", "_replace_dialog"):
            dialog = getattr(self, attr, None)
            if dialog is not None:
                dialog.close()
                if attr == "_quality_dialog" and dialog.get_parent() is self.quality_container:
                    self.quality_container.remove(dialog)
                setattr(self, attr, None)
        self._show_subtitle_list()

    def _select_issue_entry(self, position):
        """Navigate to a quality issue or find result without starting playback."""
        if self.document is None or not 0 <= position < len(self.document.entries):
            return
        self.subtitle_list.select_entry(position)
        if self.video_player and self.current_video_file:
            self.video_player.seek(
                self.document.entries[position].start_time.total_milliseconds / 1000.0)

    def _on_quality_check(self, action, param):
        if self.document is None or _is_window_translating(self):
            return
        from gsub.widgets.quality_panel import QualityPanel

        self.editor_panel.flush_pending_changes()
        if self._quality_dialog is None:
            settings = self._preferences.quality_settings

            def save_settings(updated):
                config_dir = self._get_config_dir()
                config = self._load_config()
                config["quality_settings"] = updated.to_dict()
                self._save_config(config)
                self._preferences = merge_player_conf(self._preferences, config_dir)
                self._preferences.quality_settings = updated
                save_preferences(self._preferences, config_dir)
                if hasattr(self.editor_panel, "set_quality_settings"):
                    self.editor_panel.set_quality_settings(
                        updated,
                        highlight_live=self._preferences.highlight_quality_issues_live,
                    )

            self._quality_dialog = QualityPanel(
                self, self.document, self._select_issue_entry,
                settings=settings, on_settings_changed=save_settings,
                on_apply=self._execute_edit_command,
                on_close=self._show_subtitle_list,
                on_before_action=self.editor_panel.flush_pending_changes)
            self.quality_container.append(self._quality_dialog)
        else:
            self._quality_dialog.present()
        self.review_stack.set_visible_child_name("quality")

    # --- Subtitle translation workflow ---------------------------------------

    def _on_translation_settings_changed(self, updated: TranslationSettings):
        """Persist translation settings changes into unified AppPreferences."""
        new_settings = TranslationSettings.from_dict(updated.to_dict())
        if self._preferences.translation_settings == new_settings:
            return
        self._preferences.translation_settings = new_settings
        save_preferences(self._preferences, self._get_config_dir())
        batch_dialog = getattr(self, "_batch_translate_dialog", None)
        if batch_dialog is not None and hasattr(batch_dialog, "update_settings"):
            batch_dialog.update_settings(new_settings)

    def _entry_session_key(self, entry):
        """Return the stable tracking key for ``entry`` in the active session."""
        return getattr(self._translation_session, "entry_key", id)(entry)

    def _cue_has_meaningful_reference(self, entry, index: int) -> bool:
        """Return True when ``entry`` has a meaningful original reference to display."""
        if not self._translation_session.is_active or entry is None:
            return False
        orig = self._translation_session.get_original_text(entry, index)
        if orig is None:
            return False
        if self._translation_session.reference_path is not None:
            return True
        if self._translation_session.get_status(entry) != CueStatus.UNTRANSLATED:
            return True
        ekey = self._entry_session_key(entry)
        return ekey in self._translated_text_by_entry and entry.text != orig

    def _has_meaningful_reference(self) -> bool:
        """Return True when the translation session holds meaningful reference data."""
        if self.document is None or not self._translation_session.is_active:
            return False
        for idx, entry in enumerate(self.document.entries):
            if self._cue_has_meaningful_reference(entry, idx):
                return True
        return False

    def _selected_cue_has_meaningful_reference(self) -> bool:
        """Return True when exactly one cue is selected and has a meaningful reference."""
        if self.document is None or not self._translation_session.is_active:
            return False
        positions = self.subtitle_list.get_selected_positions()
        if len(positions) != 1:
            return False
        index = positions[0]
        if not (0 <= index < len(self.document.entries)):
            return False
        return self._cue_has_meaningful_reference(self.document.entries[index], index)

    def _sync_toggle_reference_action(self) -> None:
        """Keep stateful win.toggle-reference sensitivity and boolean state in sync."""
        toggle_ref_action = getattr(self, "_actions", {}).get("toggle-reference")
        if toggle_ref_action is None:
            return
        in_compat = self.content_stack.get_visible_child_name() == "compatibility"
        has_dialog = self.get_visible_dialog() is not None
        editor_doc = (
            self.current_view == "editor"
            and not in_compat
            and not has_dialog
            and self.document is not None
        )
        can_toggle = editor_doc and self._selected_cue_has_meaningful_reference()
        card_visible = (
            self.editor_panel.reference_card.get_visible()
            if hasattr(self.editor_panel, "reference_card")
            else self._reference_visible
        )
        shown = bool(can_toggle and self._reference_visible and card_visible)
        toggle_ref_action.set_enabled(can_toggle)
        current_state = toggle_ref_action.get_state()
        if current_state is None or current_state.get_boolean() != shown:
            toggle_ref_action.set_state(GLib.Variant.new_boolean(shown))

    @classmethod
    def _command_contains_translation(cls, command) -> bool:
        if isinstance(command, TranslateEntriesCommand):
            return True
        children = getattr(command, "_commands", None)
        if children:
            return any(cls._command_contains_translation(child) for child in children)
        return False

    def _has_translation_commands_in_history(self) -> bool:
        """Return True if undo or redo history still contains a translation command."""
        mgr = getattr(self, "command_manager", None)
        if mgr is None:
            return False
        return any(
            self._command_contains_translation(cmd)
            for stack in (
                getattr(mgr, "_undo_stack", ()),
                getattr(mgr, "_redo_stack", ()),
            )
            for cmd in stack
        )

    def _maybe_cleanup_untouched_translation_session(self) -> None:
        """Drop an empty/untouched translation session when TranslationPanel is closed."""
        if self._is_translating():
            return
        if self.review_stack.get_visible_child_name() == "translation":
            return
        if self._has_meaningful_reference():
            return
        if self._has_translation_commands_in_history():
            # Keep snapshotted originals parked silently so Redo / Undo-Revert
            # can restore the Original Reference card and originals cleanly.
            if self._reference_visible:
                self._reference_visible = False
                self._sync_editor_reference_card()
            return
        if self._translation_session.is_active or self._translated_text_by_entry:
            self._translation_session.clear()
            self._translated_text_by_entry.clear()
            self._reference_visible = False
            self._reference_dismissed_by_user = False
            self._reference_hidden_while_empty = False
            self._sync_editor_reference_card()
            self._update_document_actions()

    def _hide_reference_if_unmeaningful(self) -> None:
        """Auto-hide the reference card when no meaningful reference data remains."""
        if self._reference_visible and not self._has_meaningful_reference():
            self._reference_visible = False
            self._reference_hidden_while_empty = True

    def _on_translation_session_changed(self):
        """Sync reference card and actions when the translation session changes."""
        if getattr(self, "_window_closing", False):
            return
        if not self._reference_dismissed_by_user and self._has_meaningful_reference():
            self._reference_visible = True
            self._reference_hidden_while_empty = False
        self._sync_editor_reference_card()
        self._update_document_actions()

    def _on_translation_run_finished(self, result):
        """Sync reference visibility/history after a TranslationPanel run completes."""
        if getattr(self, "_window_closing", False):
            return
        if self.document is not None and result is not None and result.translations:
            entry_count = len(self.document.entries)
            for idx, translated_text in result.translations.items():
                if 0 <= idx < entry_count:
                    ekey = self._entry_session_key(self.document.entries[idx])
                    self._translated_text_by_entry.setdefault(ekey, set()).add(
                        translated_text
                    )

        has_outcomes = bool(
            result is not None
            and (result.translations or result.errors or result.skipped)
        )
        if has_outcomes and self._translation_session.is_active:
            self._reference_dismissed_by_user = False
            self._reference_hidden_while_empty = False
            if self._has_meaningful_reference():
                self._reference_visible = True
            self._sync_editor_reference_card()
            self._update_document_actions()
            return

        self._maybe_cleanup_untouched_translation_session()

    def _on_translation_busy_changed(self, busy: bool):
        """Sync editor reference card and window actions while translating."""
        if getattr(self, "_window_closing", False):
            return
        self._translation_busy = bool(busy)
        if hasattr(self.editor_panel, "set_reference_busy"):
            self.editor_panel.set_reference_busy(self._translation_busy)
        self._update_document_actions()
        self._update_undo_redo_buttons()

    def _on_translation_cue_selected(self, position: int):
        """Navigate to a cue clicked in TranslationPanel without wiping its checkboxes."""
        self._navigating_from_translation_panel = True
        try:
            self._select_issue_entry(position)
        finally:
            self._navigating_from_translation_panel = False

    def _on_translation_panel_closed(self):
        """Return to the subtitle list and drop untouched translation sessions."""
        self._show_subtitle_list()
        self._maybe_cleanup_untouched_translation_session()
        self._update_document_actions()

    def _on_editor_close_reference(self, _panel):
        """Hide EditorPanel's Original Reference card while keeping session originals."""
        self._reference_visible = False
        self._reference_dismissed_by_user = True
        self._reference_hidden_while_empty = False
        self._sync_editor_reference_card()
        self._update_document_actions()

    def _on_toggle_reference_change_state(self, action, value):
        """Handle stateful win.toggle-reference state changes."""
        if not self._selected_cue_has_meaningful_reference():
            self._sync_toggle_reference_action()
            return
        desired = bool(value.get_boolean())
        self._reference_visible = desired
        self._reference_dismissed_by_user = not desired
        self._reference_hidden_while_empty = False
        action.set_state(GLib.Variant.new_boolean(desired))
        self._sync_editor_reference_card()
        self._update_document_actions()

    def _on_toggle_reference(self, _action, _param):
        """Toggle visibility of EditorPanel's Original Reference card."""
        toggle_ref_action = self._actions.get("toggle-reference")
        if toggle_ref_action is None or not toggle_ref_action.get_enabled():
            return
        current = toggle_ref_action.get_state()
        desired = not (current.get_boolean() if current is not None else self._reference_visible)
        self._on_toggle_reference_change_state(
            toggle_ref_action, GLib.Variant.new_boolean(desired)
        )

    def _ensure_translation_panel(
        self, show: bool = True, *, force_selected_scope: bool = False
    ):
        """Ensure an active translation session and TranslationPanel exist."""
        if self.document is None:
            return None
        from gsub.widgets.translation_panel import TranslationPanel

        self.editor_panel.flush_pending_changes()
        if not self._translation_session.is_active:
            self._translation_session.snapshot_document(self.document)

        was_visible = self.review_stack.get_visible_child_name() == "translation"
        if self._translation_panel is None:
            panel_holder = []

            def _apply_from_panel(translations, rtl_style_names, description):
                panel = panel_holder[0] if panel_holder else None
                if (
                    panel is None
                    or panel is not self._translation_panel
                    or panel.document is not self.document
                ):
                    return False
                return self._apply_translations(
                    translations,
                    rtl_style_names,
                    description,
                    source_document=panel.document,
                )

            panel = TranslationPanel(
                self,
                self.document,
                self._translation_session,
                self._preferences.translation_settings,
                secret_store=self._secret_store,
                service=self._translation_service,
                on_select=self._on_translation_cue_selected,
                on_apply_translations=_apply_from_panel,
                on_revert_cue=self._revert_translated_cue,
                on_settings_changed=self._on_translation_settings_changed,
                on_open_preferences=lambda: self._open_preferences(
                    initial_page="translation"
                ),
                on_export_translated=lambda: self._on_export_translated(None, None),
                on_load_reference=lambda: self._on_load_reference_subtitle(None, None),
                on_clear_reference=lambda: self._on_clear_reference(None, None),
                on_before_action=self.editor_panel.flush_pending_changes,
                on_session_changed=self._on_translation_session_changed,
                on_run_finished=self._on_translation_run_finished,
                on_busy_changed=self._on_translation_busy_changed,
                on_close=self._on_translation_panel_closed,
            )
            panel_holder.append(panel)
            self._translation_panel = panel
            self.translation_container.append(self._translation_panel)
        else:
            if (
                self._translation_panel.document is not self.document
                or self._translation_panel.session is not self._translation_session
            ):
                self._translation_panel.set_document(
                    self.document, self._translation_session
                )
            self._translation_panel.set_settings(
                self._preferences.translation_settings
            )
            if show:
                self._translation_panel.present()

        if not was_visible or force_selected_scope:
            positions = self.subtitle_list.get_selected_positions()
            self._translation_panel.set_selected_indices(
                positions, auto_select_scope=True
            )
            if (
                force_selected_scope
                and positions
                and not self._translation_panel.is_running
            ):
                scope_ids = getattr(self._translation_panel, "_scope_ids", None)
                if scope_ids and "selected" in scope_ids:
                    self._translation_panel.scope_dropdown.set_selected(
                        scope_ids.index("selected")
                    )
        if show:
            self.review_stack.set_visible_child_name("translation")
        self._sync_editor_reference_card()
        self._update_document_actions()
        return self._translation_panel

    def _on_translate(self, _action, _param):
        """Open the persistent TranslationPanel for the current document."""
        if self.document is None:
            return
        if self._has_meaningful_reference() and not self._reference_dismissed_by_user:
            self._reference_visible = True
            self._reference_hidden_while_empty = False
        self._ensure_translation_panel(show=True)

    def _on_translate_selected(self, _action, _param):
        """Open TranslationPanel pre-scoped to the selected subtitle rows."""
        if self.document is None:
            return
        if self._has_meaningful_reference() and not self._reference_dismissed_by_user:
            self._reference_visible = True
            self._reference_hidden_while_empty = False
        self._ensure_translation_panel(show=True, force_selected_scope=True)

    def _on_editor_translate_cue(self, _panel):
        """Translate the currently selected cue from EditorPanel's reference card."""
        if self.document is None:
            return
        pos = self.editor_panel.current_position
        if pos < 0:
            pos = self.subtitle_list.get_selected_position()
        if not (0 <= pos < len(self.document.entries)):
            return
        panel = self._ensure_translation_panel(show=True)
        if panel is not None:
            panel.translate_single_cue(pos)

    def _on_editor_revert_cue(self, _panel):
        """Revert the currently selected cue to its snapshotted original text."""
        if self.document is None:
            return
        pos = self.editor_panel.current_position
        if pos < 0:
            pos = self.subtitle_list.get_selected_position()
        if not (0 <= pos < len(self.document.entries)):
            return
        self._revert_translated_cue(pos)

    def _apply_translations(
        self,
        translations: dict[int, str],
        rtl_style_names: list[str],
        description: str,
        *,
        source_document=None,
    ) -> bool:
        """Apply a batch of translated cues and optional ASS RTL encodings atomically."""
        if getattr(self, "_window_closing", False) or self.document is None or not translations:
            return False
        if source_document is not None and source_document is not self.document:
            return False

        self.editor_panel.flush_pending_changes()
        _reset_coalesce(self.command_manager)

        cmd = TranslateEntriesCommand(
            self.document,
            translations,
            rtl_style_names=rtl_style_names,
            description=description,
        )
        if not cmd.changed:
            return False

        self.command_manager.execute(cmd)

        entry_count = len(self.document.entries)
        for idx in cmd.changed_indices:
            if 0 <= idx < entry_count:
                entry = self.document.entries[idx]
                ekey = self._entry_session_key(entry)
                self._translated_text_by_entry.setdefault(ekey, set()).add(entry.text)
                if self._translation_session.is_active:
                    self._translation_session.mark_translated(entry)

        self._reference_dismissed_by_user = False
        self._reference_hidden_while_empty = False
        if self._translation_session.is_active:
            self._reference_visible = True

        self.subtitle_list.refresh(preserve_selection=True)
        self._update_editor_after_change()
        self._update_selection_actions()
        if self.current_view == "editor":
            self._update_title()
            self._update_status()
        else:
            self._update_list_header()
        self._document_mutated()
        self._refresh_video_preview()
        self._sync_editor_reference_card()

        count = cmd.applied_count
        if count == 1:
            base_msg = _("Translated 1 subtitle")
        elif count > 1:
            base_msg = _("Translated %d subtitles") % count
        else:
            base_msg = description or _("Translated subtitles")

        updated_styles = cmd.updated_style_names
        if len(updated_styles) == 1:
            toast = _(
                "%(base)s · Enabled RTL layout (Encoding = -1) for “%(style)s”"
            ) % {"base": base_msg, "style": updated_styles[0]}
        elif updated_styles:
            toast = _(
                "%(base)s · Enabled RTL layout (Encoding = -1) for %(count)d styles"
            ) % {"base": base_msg, "count": len(updated_styles)}
        else:
            toast = base_msg
        self._show_toast(toast)
        return True

    def _revert_translated_cue(self, index: int) -> bool:
        """Revert one cue to its original reference text as an undoable command."""
        if self.document is None or not (0 <= index < len(self.document.entries)):
            return False
        if self._translation_panel is not None and self._translation_panel.is_running:
            return False

        self.editor_panel.flush_pending_changes()
        entry = self.document.entries[index]
        orig = self._translation_session.get_original_text(entry, index)
        if orig is None:
            return False

        if entry.text != orig:
            _reset_coalesce(self.command_manager)
            cmd = TranslateEntriesCommand(
                self.document,
                {index: orig},
                description=_("Revert subtitle #%d to original") % (index + 1),
            )
            if not cmd.changed:
                return False
            self.command_manager.execute(cmd)
            self._translation_session.mark_reverted(entry)
            self._hide_reference_if_unmeaningful()
            self.subtitle_list.refresh_entry(index)
            self._update_editor_after_change()
            self._update_title()
            self._document_mutated()
            self._refresh_video_preview()
            self._sync_editor_reference_card()
            if self._translation_panel is not None:
                self._translation_panel.refresh()
            self._show_toast(_("Reverted subtitle #%d to original") % (index + 1))
            return True

        if self._translation_session.get_status(entry) != CueStatus.UNTRANSLATED:
            self._translation_session.mark_reverted(entry)
            ekey = self._entry_session_key(entry)
            self._translated_text_by_entry.pop(ekey, None)
            self._hide_reference_if_unmeaningful()
            self._sync_editor_reference_card()
            self._maybe_cleanup_untouched_translation_session()
            self._update_document_actions()
            if self._translation_panel is not None:
                self._translation_panel.refresh()
            return True
        return False

    def _sync_editor_reference_card(self) -> None:
        """Update EditorPanel's read-only Original Reference card for the selected cue."""
        if not hasattr(self.editor_panel, "set_reference_text"):
            self._sync_toggle_reference_action()
            return
        if (
            not self._reference_visible
            or not self._translation_session.is_active
            or self.document is None
        ):
            self.editor_panel.clear_reference()
            self._sync_toggle_reference_action()
            return

        positions = self.subtitle_list.get_selected_positions()
        if len(positions) != 1:
            self.editor_panel.clear_reference()
            self._sync_toggle_reference_action()
            return

        index = positions[0]
        if not (0 <= index < len(self.document.entries)):
            self.editor_panel.clear_reference()
            self._sync_toggle_reference_action()
            return

        entry = self.document.entries[index]
        if not self._cue_has_meaningful_reference(entry, index):
            self.editor_panel.clear_reference()
            self._sync_toggle_reference_action()
            return

        orig = self._translation_session.get_original_text(entry, index)
        if orig is None:
            self.editor_panel.clear_reference()
            self._sync_toggle_reference_action()
            return

        status = self._translation_session.get_status(entry)
        error_msg = self._translation_session.get_error(entry)
        status_label, status_css = _TRANSLATION_STATUS_META.get(status, (None, None))
        ref_path = self._translation_session.reference_path
        title = (
            _("Reference (%s)") % os.path.basename(ref_path)
            if ref_path
            else _("Original Reference")
        )
        can_revert = (entry.text != orig) or (
            status in (CueStatus.TRANSLATED, CueStatus.EDITED)
        )
        self.editor_panel.set_reference_text(
            orig,
            title=title,
            status=status_label,
            status_css=status_css,
            error_message=error_msg or None,
            can_translate=True,
            can_revert=can_revert,
        )
        self._sync_toggle_reference_action()

    def _reconcile_translation_session_after_history(
        self,
        before_texts: dict[object, str] | None,
        *,
        from_history: bool = True,
    ) -> None:
        """Keep per-cue translation status aligned with entry text after edits/undo/redo."""
        if (
            before_texts is None
            or not self._translation_session.is_active
            or self.document is None
        ):
            return

        has_external_ref = self._translation_session.reference_path is not None
        any_text_changed = False
        current_keys: set[object] = set()

        for idx, entry in enumerate(self.document.entries):
            ekey = self._entry_session_key(entry)
            current_keys.add(ekey)
            if before_texts.get(ekey) == entry.text:
                continue
            any_text_changed = True
            orig = self._translation_session.get_original_text(entry, idx)
            if orig is None:
                continue
            status = self._translation_session.get_status(entry)
            translated_versions = self._translated_text_by_entry.get(ekey)
            if from_history:
                is_tracked = (
                    has_external_ref
                    or bool(translated_versions)
                    or status != CueStatus.UNTRANSLATED
                )
            else:
                is_tracked = has_external_ref or status != CueStatus.UNTRANSLATED
            if not is_tracked:
                continue
            if entry.text == orig:
                self._translation_session.mark_reverted(entry)
            elif translated_versions and entry.text in translated_versions:
                self._translation_session.mark_translated(entry)
            else:
                self._translation_session.mark_edited(entry)

        entries_removed = bool(set(before_texts.keys()) - current_keys)
        if not any_text_changed and not entries_removed:
            return

        if self._has_meaningful_reference():
            if (
                from_history
                and self._reference_hidden_while_empty
                and not self._reference_dismissed_by_user
            ):
                self._reference_visible = True
                self._reference_hidden_while_empty = False
        else:
            self._hide_reference_if_unmeaningful()
            if (
                not from_history
                and not has_external_ref
                and not self._has_translation_commands_in_history()
            ):
                # Keep untouched panel snapshot aligned with pre-translation edits.
                self._translation_session.snapshot_document(
                    self.document, preserve_existing=False
                )

    def _on_export_translated(self, _action, _param):
        """Open a Save dialog to export a translated copy without changing file_path."""
        if self.document is None:
            return
        if self._translation_panel is not None and self._translation_panel.is_running:
            return

        self.editor_panel.flush_pending_changes()
        source_document = self.document

        dialog = Gtk.FileDialog()
        dialog.set_title(_("Export Translated Copy"))

        filters = Gio.ListStore.new(Gtk.FileFilter)

        filter_srt = Gtk.FileFilter()
        filter_srt.set_name(_("SRT Files (*.srt)"))
        filter_srt.add_pattern("*.srt")
        filters.append(filter_srt)

        filter_ass = Gtk.FileFilter()
        filter_ass.set_name(_("ASS Files (*.ass)"))
        filter_ass.add_pattern("*.ass")
        filters.append(filter_ass)

        filter_ssa = Gtk.FileFilter()
        filter_ssa.set_name(_("SSA Files (*.ssa)"))
        filter_ssa.add_pattern("*.ssa")
        filters.append(filter_ssa)

        filter_vtt = Gtk.FileFilter()
        filter_vtt.set_name(_("WebVTT Files (*.vtt)"))
        filter_vtt.add_pattern("*.vtt")
        filters.append(filter_vtt)

        dialog.set_filters(filters)
        if source_document.format == SubtitleFormat.SRT:
            dialog.set_default_filter(filter_srt)
        elif source_document.format == SubtitleFormat.SSA:
            dialog.set_default_filter(filter_ssa)
        elif source_document.format == SubtitleFormat.VTT:
            dialog.set_default_filter(filter_vtt)
        else:
            dialog.set_default_filter(filter_ass)

        target_lang = (
            self._translation_panel.settings.target_language
            if self._translation_panel is not None
            else self._preferences.translation_settings.target_language
        )
        suggested_name = suggest_translated_filename(
            source_document.file_path, target_lang, source_document.format
        )
        dialog.set_initial_name(suggested_name)

        initial_dir = (
            os.path.dirname(source_document.file_path)
            if source_document.file_path
            else self.last_directory
        )
        if initial_dir and os.path.isdir(initial_dir):
            dialog.set_initial_folder(Gio.File.new_for_path(initial_dir))

        dialog.save(
            self,
            None,
            lambda chooser, result: self._on_export_translated_response(
                chooser, result, source_document
            ),
        )

    def _on_export_translated_response(self, dialog, result, source_document):
        """Handle the Export Translated Copy file dialog response."""
        try:
            gfile = dialog.save_finish(result)
            if not gfile:
                return
            file_path = gfile.get_path()
            if not file_path:
                self._show_error(_("Cannot export subtitles: no local file path"))
                return
            if source_document is not None and source_document is not self.document:
                self._show_error(
                    _(
                        "The document changed while the export dialog was open. "
                        "Try exporting again."
                    )
                )
                return
            self._export_translated_to_path(file_path, source_document=source_document)
        except GLib.Error as error:
            if not error.matches(Gtk.DialogError.quark(), Gtk.DialogError.DISMISSED):
                self._show_error(_("Error exporting translated copy: %s") % error.message)
        except Exception as error:
            self._show_error(_("Error exporting translated copy: %s") % str(error))

    def _export_translated_to_path(
        self, file_path: str, source_document=None
    ) -> bool:
        """Write a serialized copy of the document to ``file_path`` without mutating state."""
        self.editor_panel.flush_pending_changes()
        document = source_document if source_document is not None else self.document
        if document is None:
            return False

        try:
            ext = os.path.splitext(file_path)[1].lower()
            target_format = None
            if ext == ".srt":
                target_format = SubtitleFormat.SRT
            elif ext == ".ass":
                target_format = SubtitleFormat.ASS
            elif ext == ".ssa":
                target_format = SubtitleFormat.SSA
            elif ext == ".vtt":
                target_format = SubtitleFormat.VTT

            export_doc = document
            if target_format is not None and target_format != document.format:
                from gsub.converters import FormatConverter

                export_doc = FormatConverter.convert(document, target_format)

            if export_doc.format == SubtitleFormat.SRT:
                content = SRTParser.serialize(export_doc)
            elif export_doc.format == SubtitleFormat.VTT:
                content = VTTParser.serialize(export_doc)
            else:
                content = ASSParser.serialize(export_doc)

            doc_enc = (getattr(document, "encoding", None) or "utf-8").strip()
            norm_enc = doc_enc.lower().replace("_", "-")
            used_enc = "utf-8" if norm_enc in ("utf-8", "utf8", "auto", "") else doc_enc
            try:
                encode_subtitle_bytes(content, used_enc)
            except (UnicodeEncodeError, LookupError):
                used_enc = "utf-8"

            atomic_write_text(file_path, content, used_enc)
            self._save_last_directory(os.path.dirname(file_path))
            self._show_toast(
                _("Exported translated copy: %s") % os.path.basename(file_path)
            )
            return True
        except Exception as error:
            self._show_error(_("Error exporting translated copy: %s") % str(error))
            return False

    def _on_load_reference_subtitle(self, _action, _param):
        """Open a file chooser to load an external reference subtitle file."""
        if self.document is None:
            return
        if self._translation_panel is not None and self._translation_panel.is_running:
            return

        self.editor_panel.flush_pending_changes()
        source_document = self.document
        dialog = Gtk.FileDialog()
        dialog.set_title(_("Load Reference Subtitle"))

        filters = Gio.ListStore.new(Gtk.FileFilter)

        filter_all_subs = Gtk.FileFilter()
        filter_all_subs.set_name(_("All Subtitle Files"))
        filter_all_subs.add_pattern("*.srt")
        filter_all_subs.add_pattern("*.ass")
        filter_all_subs.add_pattern("*.ssa")
        filter_all_subs.add_pattern("*.vtt")
        filters.append(filter_all_subs)

        filter_srt = Gtk.FileFilter()
        filter_srt.set_name(_("SRT Files"))
        filter_srt.add_pattern("*.srt")
        filters.append(filter_srt)

        filter_ass = Gtk.FileFilter()
        filter_ass.set_name(_("ASS/SSA Files"))
        filter_ass.add_pattern("*.ass")
        filter_ass.add_pattern("*.ssa")
        filters.append(filter_ass)

        filter_vtt = Gtk.FileFilter()
        filter_vtt.set_name(_("WebVTT Files"))
        filter_vtt.add_pattern("*.vtt")
        filters.append(filter_vtt)

        dialog.set_filters(filters)
        dialog.set_default_filter(filter_all_subs)

        initial_dir = (
            os.path.dirname(self.current_file)
            if self.current_file
            else self.last_directory
        )
        if initial_dir and os.path.isdir(initial_dir):
            dialog.set_initial_folder(Gio.File.new_for_path(initial_dir))

        dialog.open(
            self,
            None,
            lambda chooser, result: self._on_load_reference_response(
                chooser, result, source_document
            ),
        )

    def _on_load_reference_response(self, dialog, result, source_document=None):
        """Handle Load Reference Subtitle file dialog response."""
        try:
            gfile = dialog.open_finish(result)
            if not gfile or getattr(self, "_window_closing", False):
                return
            if source_document is not None and source_document is not self.document:
                self._show_error(
                    _(
                        "The document changed while the reference dialog was open. "
                        "Try loading the reference again."
                    )
                )
                return
            self._load_reference_file(gfile)
        except GLib.Error as error:
            if not error.matches(Gtk.DialogError.quark(), Gtk.DialogError.DISMISSED):
                self._show_error(_("Error loading reference file: %s") % error.message)
        except Exception as error:
            self._show_error(_("Error loading reference file: %s") % str(error))

    def _load_reference_file(self, gfile: Gio.File) -> bool:
        """Parse an external subtitle file and align it as the translation reference."""
        if self.document is None:
            return False
        if self._translation_panel is not None and self._translation_panel.is_running:
            return False
        try:
            file_path = gfile.get_path() if gfile is not None else None
            if not file_path:
                self._show_error(_("Cannot load reference file: no local file path"))
                return False

            success, contents, _etag = gfile.load_contents(None)
            if not success:
                self._show_error(_("Failed to load reference file"))
                return False

            used_encoding, content = self._decode_raw_bytes(bytes(contents))
            ext = os.path.splitext(file_path)[1].lower()
            ref_doc, _warnings = parse_subtitle_document(
                content, ext, encoding=used_encoding
            )
            if ref_doc is None:
                self._show_error(_("Unsupported reference subtitle format"))
                return False

            if not ref_doc.entries or not self.document.entries:
                self._show_toast(_("Reference subtitle has no matching entries"))
                return False

            matched = self._translation_session.load_external_reference(
                self.document, ref_doc, file_path
            )
            if matched == 0:
                self._show_toast(_("Reference subtitle has no matching entries"))
                return False

            self._translated_text_by_entry.clear()
            self._reference_dismissed_by_user = False
            self._reference_hidden_while_empty = False
            self._reference_visible = True
            self._sync_editor_reference_card()
            if self._translation_panel is not None:
                self._translation_panel.refresh()
            self._update_document_actions()
            self._show_toast(_("Loaded reference: %s") % os.path.basename(file_path))
            return True
        except Exception as error:
            self._show_error(_("Error loading reference file: %s") % str(error))
            return False

    def _on_clear_reference(self, _action, _param):
        """Clear original reference text and per-cue translation statuses."""
        if self._translation_panel is not None and self._translation_panel.is_running:
            return
        was_active = self._translation_session.is_active
        self._translation_session.clear()
        self._translated_text_by_entry.clear()
        self._reference_visible = False
        self._reference_dismissed_by_user = False
        self._reference_hidden_while_empty = False
        if hasattr(self.editor_panel, "clear_reference"):
            self.editor_panel.clear_reference()
        if self._translation_panel is not None:
            self._translation_panel.refresh()
        self._update_document_actions()
        if was_active:
            self._show_toast(_("Reference cleared"))

    def _on_find_match_highlight(self, position: int, start: int = 0, end: int = 0):
        """Highlight the current find-and-replace match inside the editor."""
        if not hasattr(self.editor_panel, "highlight_match"):
            return
        if (
            self.document is None
            or not (0 <= position < len(self.document.entries))
            or end <= start
        ):
            self.editor_panel.clear_match_highlight()
            return
        dialog = getattr(self, "_replace_dialog", None)
        field = getattr(dialog, "current_search_field", "visible") if dialog is not None else "visible"
        entry = self.document.entries[position]
        mapped = map_match_to_editor_span(
            entry.text, self.document.format, field, start, end
        )
        if mapped is not None:
            self.editor_panel.highlight_match(*mapped)
        else:
            self.editor_panel.clear_match_highlight()

    def _on_find_replace_closed(self, dialog):
        if hasattr(self.editor_panel, "clear_match_highlight"):
            self.editor_panel.clear_match_highlight()
        if self._replace_dialog is dialog:
            self._replace_dialog = None

    def _select_replace_match(self, position):
        """Select a Find & Replace match without overwriting selection scope."""
        self._navigating_replace_match = True
        try:
            self._select_issue_entry(position)
        finally:
            self._navigating_replace_match = False

    def _on_replace(self, action, param):
        if self.current_view == "batch":
            self._on_batch_find_replace()
            return
        if self.document is None:
            return
        from gsub.widgets.find_replace_dialog import FindReplaceDialog

        self.editor_panel.flush_pending_changes()
        if self._replace_dialog is None:
            self._replace_dialog = FindReplaceDialog(
                self,
                self.document,
                self.subtitle_list.get_selected_positions(),
                on_apply=self._execute_edit_command,
                on_select=self._select_replace_match,
                on_match_highlight=self._on_find_match_highlight,
            )
            self._replace_dialog.connect("closed", self._on_find_replace_closed)
            self._replace_dialog.present()
        elif self._replace_dialog.get_parent() is None:
            self._replace_dialog.present()
        else:
            self._replace_dialog.search_entry.grab_focus()

    def _on_batch_find_replace(self):
        items = self.batch_file_list.get_selected_files()
        if not items:
            self._show_toast(_("Select one or more files first"))
            return

        def on_apply(cmd):
            if cmd is None or not getattr(cmd, "changed", True):
                return False
            self.batch_command_manager.execute(cmd)
            self._refresh_batch_after_change()
            self._show_toast(cmd.description())
            return True

        dialog = BatchFindReplaceDialog(self, items, on_apply=on_apply)
        dialog.present(self)

    def _on_batch_translate_requested(self, *_args):
        """Open BatchTranslateDialog for the checked batch files."""
        if getattr(self, "_batch_translate_dialog", None) is not None:
            return
        selected = self.batch_file_list.get_selected_files()
        if not selected:
            self._show_toast(_("Select at least one file to translate"))
            return

        from gsub.widgets.batch_translate_dialog import BatchTranslateDialog

        self.batch_operations.flush_pending_edits()

        def on_complete(command, updated_settings, summary):
            if getattr(self, "_window_closing", False):
                return
            if isinstance(updated_settings, TranslationSettings):
                self._on_translation_settings_changed(updated_settings)
                if self._translation_panel is not None:
                    self._translation_panel.set_settings(updated_settings)

            if command is not None and command.changed:
                self.batch_command_manager.execute(command)
                self._refresh_batch_after_change()

            translated_files = (
                command.changed_count
                if (command is not None and command.changed)
                else 0
            )
            translated_cues = (
                command.applied_count
                if (command is not None and command.changed)
                else 0
            )
            failed_files = (
                int(summary.get("failed_files", 0))
                if isinstance(summary, dict)
                else 0
            )
            cancelled = (
                bool(summary.get("cancelled", False))
                if isinstance(summary, dict)
                else False
            )

            if cancelled:
                if translated_files > 0:
                    toast = _(
                        "Batch translation cancelled — updated %(files)d file(s) "
                        "(%(cues)d subtitle(s))"
                    ) % {"files": translated_files, "cues": translated_cues}
                else:
                    toast = _("Batch translation cancelled")
            elif translated_files > 0 and failed_files > 0:
                toast = _(
                    "Translated %(files)d file(s) (%(cues)d subtitle(s)); "
                    "%(failed)d file(s) failed"
                ) % {
                    "files": translated_files,
                    "cues": translated_cues,
                    "failed": failed_files,
                }
            elif translated_files > 0:
                toast = _(
                    "Translated %(files)d file(s) (%(cues)d subtitle(s))"
                ) % {"files": translated_files, "cues": translated_cues}
            elif failed_files > 0:
                toast = _("Batch translation failed for %d file(s)") % failed_files
            else:
                toast = _("No subtitles changed")
            self._show_toast(toast)

        def open_batch_preferences():
            provider_id = (
                self._batch_translate_dialog.get_selected_provider()
                if self._batch_translate_dialog is not None
                else None
            )
            self._open_preferences(
                initial_page="translation",
                translation_provider=provider_id,
            )

        dialog = BatchTranslateDialog(
            selected,
            self._preferences.translation_settings,
            secret_store=self._secret_store,
            service=self._translation_service,
            on_complete=on_complete,
            on_open_preferences=open_batch_preferences,
        )

        def on_closed(dlg):
            if self._batch_translate_dialog is dlg:
                self._batch_translate_dialog = None

        dialog.connect("closed", on_closed)
        self._batch_translate_dialog = dialog
        dialog.present(self)

    def _execute_edit_command(self, command, selected_position=None):
        """Refresh the editor after one undoable text operation."""
        if _is_window_translating(self):
            return False
        if command is None or not getattr(command, "changed", True):
            return False
        _reset_coalesce(self.command_manager)
        before_texts = (
            {self._entry_session_key(e): e.text for e in self.document.entries}
            if self.document is not None and self._translation_session.is_active
            else None
        )
        self.command_manager.execute(command)
        self._reconcile_translation_session_after_history(
            before_texts, from_history=False
        )
        self.subtitle_list.refresh(preserve_selection=True)
        if selected_position is not None:
            self.subtitle_list.select_entry(selected_position)
        self._update_editor_after_change()
        self._update_selection_actions()
        self._update_title()
        self._update_status()
        self._document_mutated()
        self._refresh_video_preview()
        self._show_toast(command.description())
        return True

    def _on_split_entry(self, action, param):
        from gsub.commands.text_commands import SplitEntryCommand

        positions = self.subtitle_list.get_selected_positions()
        if self.document is None or len(positions) != 1:
            return
        self.editor_panel.flush_pending_changes()
        position = positions[0]
        entry = self.document.entries[position]
        split_ms = None
        if self.video_player and self.current_video_file:
            playhead = round(self.video_player.get_position() * 1000)
            if entry.start_time.total_milliseconds < playhead < entry.end_time.total_milliseconds:
                split_ms = playhead
        try:
            command = SplitEntryCommand(
                self.document, position, self.editor_panel.get_split_offset(), split_ms)
            self._execute_edit_command(command, position + 1)
        except ValueError as exc:
            self._show_toast(str(exc))

    def _on_merge_entries(self, action, param):
        from gsub.commands.text_commands import MergeEntriesCommand

        if self.document is None:
            return
        self.editor_panel.flush_pending_changes()
        positions = self.subtitle_list.get_selected_positions()
        if len(positions) < 2:
            return
        try:
            self._execute_edit_command(
                MergeEntriesCommand(self.document, positions), min(positions))
        except ValueError as exc:
            self._show_toast(str(exc))

    def _on_rebalance_text(self, action, param):
        from gsub.commands.text_commands import RebalanceTextCommand

        if self.document is None:
            return
        self.editor_panel.flush_pending_changes()
        positions = self.subtitle_list.get_selected_positions()
        if not positions:
            return
        try:
            limit = self._preferences.quality_settings.max_chars_per_line
            max_lines = self._preferences.quality_settings.max_lines
            command = RebalanceTextCommand(
                self.document,
                positions,
                max_line_length=limit,
                max_lines=max_lines,
            )
            if not self._execute_edit_command(command):
                self._show_toast(_("Selected text is already balanced"))
        except ValueError as exc:
            self._show_toast(str(exc))

    def _on_remove_entry(self, action, param):
        """Remove the selected subtitle entries."""
        if not self.document:
            return
        self.editor_panel.flush_pending_changes()
        _reset_coalesce(self.command_manager)
        positions = self.subtitle_list.get_selected_positions()
        if not positions:
            return

        # Remove in reverse order to maintain indices; a composite keeps the
        # whole removal a single undo step.
        positions_sorted = sorted(set(positions), reverse=True)
        commands = [RemoveEntryCommand(self.document, p) for p in positions_sorted]
        if len(commands) == 1:
            self.command_manager.execute(commands[0])
        else:
            self.command_manager.execute(
                CompositeCommand(commands, _("Remove subtitles")))

        self.subtitle_list.entries_removed(positions)

        # Keep the row that moved into the first removed slot selected (or
        # the previous one when the tail was removed) so the list highlight,
        # editor and selection-dependent actions stay in sync.
        remaining = len(self.document.entries)
        if remaining:
            self.subtitle_list.select_entry(min(min(positions), remaining - 1))
        else:
            self.subtitle_list.select_entry(-1)
            self.editor_panel.clear()
            self._update_selection_actions()

        self._update_title()
        self._update_status()
        self._document_mutated()
        self._refresh_video_preview()

        count = len(positions)
        if count == 1:
            self._show_toast(_("1 subtitle removed"))
        else:
            self._show_toast(_("%d subtitles removed") % count)

    def _on_duplicate_entry(self, action, param):
        """Duplicate the selected subtitle entries."""
        if not self.document:
            return
        self.editor_panel.flush_pending_changes()
        _reset_coalesce(self.command_manager)
        positions = self.subtitle_list.get_selected_positions()
        if not positions:
            return

        # Duplicate in order, adjusting positions as we go; a composite keeps
        # the whole duplication a single undo step.
        positions_sorted = sorted(set(positions))
        commands = []
        offset = 0
        for position in positions_sorted:
            commands.append(DuplicateEntryCommand(self.document, position + offset))
            offset += 1
        if len(commands) == 1:
            self.command_manager.execute(commands[0])
        else:
            self.command_manager.execute(
                CompositeCommand(commands, _("Duplicate subtitles")))

        # Splice the duplicates into the store in ascending order.
        for i, position in enumerate(positions_sorted):
            self.subtitle_list.entries_inserted(position + i + 1, 1)
        if positions_sorted:
            self.subtitle_list.select_entry(positions_sorted[-1] + offset)
        self._update_title()
        self._update_status()
        self._document_mutated()
        self._refresh_video_preview()

        count = len(positions)
        if count == 1:
            self._show_toast(_("1 subtitle duplicated"))
        else:
            self._show_toast(_("%d subtitles duplicated") % count)

    def _move_selected_entries(self, direction: int):
        """Move selected entries up (``-1``) or down (``+1``) atomically."""
        if not self.document:
            return
        self.editor_panel.flush_pending_changes()
        _reset_coalesce(self.command_manager)
        positions = self.subtitle_list.get_selected_positions()
        if not positions:
            return
        cmd = MoveEntriesCommand(self.document, positions, direction)
        if not cmd.changed:
            return
        self.command_manager.execute(cmd)
        self.subtitle_list.refresh(preserve_selection=False)
        for idx, new_pos in enumerate(cmd.new_positions):
            self.subtitle_list.select_entry(new_pos, clear_others=(idx == 0))
        self._update_editor_after_change()
        self._update_selection_actions()
        self._update_title()
        self._document_mutated()
        self._refresh_video_preview()

    def _on_move_up(self, action, param):
        """Move the selected entries up."""
        self._move_selected_entries(-1)

    def _on_move_down(self, action, param):
        """Move the selected entries down."""
        self._move_selected_entries(1)

    def _on_time_shift(self, action, param):
        """Show time shift dialog."""
        if not self.document or not self.document.entries:
            return
        self.editor_panel.flush_pending_changes()
        dialog = TimeShiftDialog(self)
        dialog.present(self)

    def _on_scale_timing(self, _action, _param):
        """Show framerate conversion / timing stretch dialog."""
        if not self.document or not self.document.entries:
            return
        self.editor_panel.flush_pending_changes()
        dialog = ScaleTimingDialog(self)
        dialog.present(self)

    def _on_resolve_overlaps(self, _action, _param):
        """Eliminate overlaps between adjacent subtitle entries."""
        if not self.document or len(self.document.entries) < 2:
            return
        self.editor_panel.flush_pending_changes()
        step_ms = step_ms_for_format(self.document.format)
        is_ass = self.document.format in (SubtitleFormat.ASS, SubtitleFormat.SSA)
        new_times = resolve_overlaps(
            self.document.entries,
            min_gap_ms=0,
            step_ms=step_ms,
            same_style_layer_only=True,
            is_ass=is_ass,
        )
        cmd = BatchTimingFixCommand(self.document, new_times, _("Resolve overlaps"))
        if not self._execute_edit_command(cmd):
            self._show_toast(_("No overlapping subtitles found"))

    def _on_enforce_min_gap(self, _action, _param):
        """Ensure at least the configured minimum gap between sequential entries."""
        if not self.document or len(self.document.entries) < 2:
            return
        self.editor_panel.flush_pending_changes()
        step_ms = step_ms_for_format(self.document.format)
        is_ass = self.document.format in (SubtitleFormat.ASS, SubtitleFormat.SSA)
        min_gap_ms = self._preferences.quality_settings.min_gap_ms
        new_times = enforce_min_gap(
            self.document.entries,
            min_gap_ms=min_gap_ms,
            step_ms=step_ms,
            same_style_layer_only=True,
            is_ass=is_ass,
        )
        cmd = BatchTimingFixCommand(self.document, new_times, _("Enforce minimum gap"))
        if not self._execute_edit_command(cmd):
            self._show_toast(_("All subtitle gaps already meet the minimum"))

    def _on_snap_to_next(self, _action, _param):
        """Snap selected cues' end times to the next cue's start time."""
        if not self.document or len(self.document.entries) < 2:
            return
        self.editor_panel.flush_pending_changes()
        positions = self.subtitle_list.get_selected_positions() or None
        step_ms = step_ms_for_format(self.document.format)
        is_ass = self.document.format in (SubtitleFormat.ASS, SubtitleFormat.SSA)
        new_times = snap_to_next(
            self.document.entries,
            positions=positions,
            step_ms=step_ms,
            same_style_layer_only=True,
            is_ass=is_ass,
        )
        cmd = BatchTimingFixCommand(self.document, new_times, _("Snap end to next start"))
        if not self._execute_edit_command(cmd):
            self._show_toast(_("No subtitles needed snapping"))

    def _apply_transform_text(self, mode: str):
        """Apply a text transformation (case, strip tags, strip SDH, RTL / BiDi)."""
        if not self.document or not self.document.entries:
            return
        self.editor_panel.flush_pending_changes()
        positions = self.subtitle_list.get_selected_positions() or None
        cmd = TransformTextCommand(self.document, positions, mode)
        if not self._execute_edit_command(cmd):
            self._show_toast(_("No matching text to transform"))

    def _on_ass_info_styles(self, action, param):
        """Show ASS/SSA Script Info dialog."""
        if not self.document or _is_window_translating(self):
            return
        if self.document.format not in (SubtitleFormat.ASS, SubtitleFormat.SSA):
            self._show_toast(_("This is only available for ASS/SSA files"))
            return

        self.editor_panel.flush_pending_changes()
        dialog = ASSInfoDialog(self)
        dialog.present(self)

    def _on_ass_styles(self, action, param):
        """Show ASS/SSA styles dialog."""
        if not self.document or _is_window_translating(self):
            return
        if self.document.format not in (SubtitleFormat.ASS, SubtitleFormat.SSA):
            self._show_toast(_("This is only available for ASS/SSA files"))
            return

        self.editor_panel.flush_pending_changes()
        dialog = ASSStylesDialog(self)
        dialog.present(self)

    def _on_bulk_apply_style(self, action, param):
        """Bulk apply a style to multiple subtitles (ASS/SSA)."""
        if not self.document or _is_window_translating(self):
            return
        if self.document.format not in (SubtitleFormat.ASS, SubtitleFormat.SSA):
            self._show_toast(_("This is only available for ASS/SSA files"))
            return
        if not self.document.entries:
            return

        self.editor_panel.flush_pending_changes()
        dialog = BulkApplyStyleDialog(self)
        dialog.present(self)

    def _on_batch_style_props(self, action, param):
        """Batch-edit style definitions: font, colours, layout (ASS/SSA)."""
        if not self.document or _is_window_translating(self):
            return
        if self.document.format not in (SubtitleFormat.ASS, SubtitleFormat.SSA):
            self._show_toast(_("This is only available for ASS/SSA files"))
            return
        if not self.document.styles:
            return

        self.editor_panel.flush_pending_changes()
        dialog = BatchStylePropsDialog(self)
        dialog.present(self)
    
    def _on_sort_by_time(self, action, param):
        """Sort subtitles by start time."""
        if self.document:
            self.editor_panel.flush_pending_changes()
            from gsub.commands import SortByTimeCommand
            cmd = SortByTimeCommand(self.document)
            self.command_manager.execute(cmd)
            self.subtitle_list.refresh(preserve_selection=True)
            self._update_title()
            self._document_mutated()
            self._refresh_video_preview()
            self._show_toast(_("Subtitles sorted by time"))
    
    # --- Batch operation handlers ---

    def _on_batch_selection_changed(self, widget):
        """Handle batch file selection changes."""
        self._refresh_batch_context()
        self._update_batch_action_buttons()
        if self.current_view == "batch":
            self._update_batch_status()

    def _on_batch_files_changed(self, widget):
        """Handle batch file list changes."""
        files = self.batch_file_list.get_all_files()
        current = {id(item) for item in files}
        removed_items = [
            self._batch_items_by_id[key]
            for key in (self._batch_items_by_id.keys() - current)
        ]
        if removed_items:
            prune_batch_history(self.batch_command_manager, removed_items)
        self._batch_items_by_id = {id(item): item for item in files}
        saved = self._batch_saved_content
        self._batch_saved_content = {}
        for item in files:
            key = id(item)
            self._batch_saved_content[key] = (
                saved[key] if key in saved else self._batch_content(item.document))
        if self.batch_file_list.file_count == 0:
            # An emptied batch is a fresh batch: drop the established format
            # so the next added file can be of any format again.
            self.batch_format = None
            self.batch_operations.reset()
        self._refresh_batch_context()
        self._update_batch_action_buttons()
        self._update_batch_status()
        self._update_undo_redo_buttons()
        self._mark_recovery_dirty()
        self._snapshot_recovery()

    @staticmethod
    def _batch_content(document):
        if document.format == SubtitleFormat.SRT:
            return SRTParser.serialize(document)
        if document.format == SubtitleFormat.VTT:
            return VTTParser.serialize(document)
        return ASSParser.serialize(document)

    def _sync_batch_items_from_documents(self):
        """Sync batch item paths with their underlying document paths."""
        for item in self.batch_file_list.get_all_files():
            doc_path = getattr(item.document, "file_path", None)
            if doc_path and item.file_path != doc_path:
                item.file_path = doc_path

    def _refresh_batch_after_change(self):
        """Update file badges and dirty states relative to their last save."""
        self._sync_batch_items_from_documents()
        files = self.batch_file_list.get_all_files()
        for item in files:
            item.modified = (self._batch_content(item.document)
                             != self._batch_saved_content[id(item)])
            item.document.modified = item.modified
        formats = {item.document.format for item in files}
        if not formats:
            self.batch_format = None
        elif len(formats) == 1:
            self.batch_format = next(iter(formats))
        elif formats <= {SubtitleFormat.ASS, SubtitleFormat.SSA}:
            self.batch_format = SubtitleFormat.ASS
        else:
            self.batch_format = None
        self.batch_file_list.refresh_items()
        self._refresh_batch_context()
        self._update_batch_action_buttons()
        if self.current_view == "batch":
            self._update_batch_status()
        self._update_undo_redo_buttons()
        self._mark_recovery_dirty()
        self._queue_recovery()

    def _refresh_batch_context(self):
        """Update batch panel context from the checked (or loaded) files."""
        all_files = self.batch_file_list.get_all_files()
        selected_files = self.batch_file_list.get_selected_files()
        selected_ass = [
            item.document for item in selected_files
            if item.document.format in (SubtitleFormat.ASS, SubtitleFormat.SSA)
        ]
        all_ass = [
            item.document for item in all_files
            if item.document.format in (SubtitleFormat.ASS, SubtitleFormat.SSA)
        ]
        ass_docs = selected_ass or all_ass
        self.batch_operations.set_ass_tools_visible(bool(all_ass) or not all_files)

        shared_names = set(compute_shared_styles(ass_docs))
        base_styles = (
            [s for s in ass_docs[0].styles if s.name in shared_names]
            if ass_docs else []
        )
        self.batch_operations.set_style_props_styles(base_styles)

        # Resolution prefill when all checked/loaded ASS/SSA docs agree
        width, height = common_resolution(ass_docs)
        target_w, target_h = (
            (width, height) if width is not None and height is not None else (1920, 1080)
        )
        self.batch_operations.set_resolution_defaults(target_w, target_h)

    def _on_batch_ops_changed(self, widget):
        """Handle batch operations changes."""
        self._update_batch_action_buttons()

    def _update_batch_action_buttons(self):
        """Enable/disable batch action buttons based on state."""
        has_files = self.batch_file_list.file_count > 0
        selected = self.batch_file_list.get_selected_files()
        has_selected = len(selected) > 0
        has_modified_selected = any(
            item.modified or item.document.modified for item in selected
        )
        has_ops = self.batch_operations.has_any_operation()

        # With no files loaded the whole operations panel stays inert (the
        # file list itself remains active so files can still be added).
        self.batch_operations.set_sensitive(has_files)

        self.batch_apply_btn.set_sensitive(has_selected and has_ops)
        self.batch_save_btn.set_sensitive(has_modified_selected)
        self.batch_save_as_btn.set_sensitive(has_selected)
        if self.current_view == "batch" and hasattr(self, "_actions"):
            self._update_document_actions()

    def _update_batch_status(self):
        """Update the status bar for batch view."""
        total = self.batch_file_list.file_count
        selected = len(self.batch_file_list.get_selected_files())
        if total == 0:
            self.status_bar.set_text(_("No files loaded."))
        else:
            fmt = batch_format_label(
                item.document for item in self.batch_file_list.get_all_files()
            )
            self.status_bar.set_text(
                _("%(total)d files (%(selected)d selected) • %(fmt)s format")
                % {"total": total, "selected": selected, "fmt": fmt}
            )

    def _on_batch_add_files(self, _action=None, _param=None):
        """Open a file dialog to add multiple subtitle files to the batch list."""
        dialog = Gtk.FileDialog()
        dialog.set_title(_("Add Subtitle Files"))

        # Set up file filters
        filters = Gio.ListStore.new(Gtk.FileFilter)

        filter_all_subs = Gtk.FileFilter()
        filter_all_subs.set_name(_("All Subtitle Files"))
        filter_all_subs.add_pattern("*.srt")
        filter_all_subs.add_pattern("*.ass")
        filter_all_subs.add_pattern("*.ssa")
        filter_all_subs.add_pattern("*.vtt")
        filters.append(filter_all_subs)

        filter_srt = Gtk.FileFilter()
        filter_srt.set_name(_("SRT Files"))
        filter_srt.add_pattern("*.srt")
        filters.append(filter_srt)

        filter_ass = Gtk.FileFilter()
        filter_ass.set_name(_("ASS/SSA Files"))
        filter_ass.add_pattern("*.ass")
        filter_ass.add_pattern("*.ssa")
        filters.append(filter_ass)

        filter_vtt = Gtk.FileFilter()
        filter_vtt.set_name(_("WebVTT Files"))
        filter_vtt.add_pattern("*.vtt")
        filters.append(filter_vtt)

        dialog.set_filters(filters)
        dialog.set_default_filter(filter_all_subs)

        # Set default filter to match existing batch format if any
        if self.batch_format == SubtitleFormat.SRT:
            dialog.set_default_filter(filter_srt)
        elif self.batch_format in (SubtitleFormat.ASS, SubtitleFormat.SSA):
            dialog.set_default_filter(filter_ass)
        elif self.batch_format == SubtitleFormat.VTT:
            dialog.set_default_filter(filter_vtt)

        if self.last_directory:
            dialog.set_initial_folder(Gio.File.new_for_path(self.last_directory))
        dialog.open_multiple(self, None, self._on_batch_add_files_response)

    def _on_batch_add_files_response(self, dialog, result):
        """Handle batch file selection dialog response."""
        try:
            files = dialog.open_multiple_finish(result)
            if not files:
                return

            self._add_batch_files(files)

        except Exception:
            pass  # User cancelled

    def _on_batch_open_in_editor(self, _widget, item):
        """Open a batch item's file in the single-file Editor."""
        file_path = getattr(item, "file_path", None)
        if not file_path:
            return
        self.open_file(Gio.File.new_for_path(file_path))

    def _add_batch_files(self, files) -> int:
        """Load subtitle files into the batch list; returns how many were added.

        Shared by the file chooser and drag-and-drop. Files whose format
        is incompatible with the batch's established format are skipped.
        """
        added = 0
        for gfile in files:
            file_path = gfile.get_path() if gfile is not None else None
            if not file_path:
                continue
            if self.batch_file_list.has_file(file_path):
                self._show_toast(
                    _("Already in batch: %s") % os.path.basename(file_path)
                )
                continue
            try:
                success, contents, _etag = gfile.load_contents(None)
                if not success:
                    continue

                used_encoding, content = self._decode_raw_bytes(bytes(contents))
                ext = os.path.splitext(file_path)[1].lower()

                doc, _warnings = parse_subtitle_document(
                    content, ext, encoding=used_encoding
                )
                if doc is None:
                    self._show_toast(
                        _("Skipped %s: unsupported file format")
                        % os.path.basename(file_path)
                    )
                    continue

                doc.file_path = file_path

                # Enforce compatible formats (ASS + SSA may be combined)
                if self.batch_format is None:
                    self.batch_format = doc.format
                elif not compatible_batch_formats(doc.format, self.batch_format):
                    self._show_toast(
                        _("Skipped %(name)s: expected %(fmt)s format")
                        % {
                            "name": os.path.basename(file_path),
                            "fmt": self.batch_format.value.upper(),
                        }
                    )
                    continue

                self.batch_file_list.add_file(doc, file_path)
                self._save_last_directory(os.path.dirname(file_path))
                self._show_toast(_("Added %s") % os.path.basename(file_path))
                added += 1

            except Exception as e:
                self._show_toast(
                    _("Error loading %(name)s: %(err)s")
                    % {"name": os.path.basename(file_path), "err": str(e)}
                )

        self._update_batch_status()
        self._update_batch_action_buttons()
        return added

    def _on_batch_apply(self):
        """Apply configured operations to all selected batch files."""
        selected = self.batch_file_list.get_selected_files()
        if not selected:
            return

        self.batch_operations.flush_pending_edits()

        if not self.batch_operations.has_any_operation():
            self._show_toast(_("No operations configured"))
            return

        offset = (
            self.batch_operations.get_time_shift_ms()
            if self.batch_operations.has_time_shift() else 0
        )
        clamped_warnings = []
        if offset < 0:
            for item in selected:
                cnt = count_clamped_entries(item.document, offset)
                if cnt > 0:
                    clamped_warnings.append((item.filename, cnt))

        # Show confirmation dialog
        summary = self.batch_operations.get_summary()
        format_label = batch_format_label(
            item.document for item in self.batch_file_list.get_all_files()
        )
        confirm = BatchConfirmDialog(
            self,
            file_count=self.batch_file_list.file_count,
            operation_summary=summary,
            selected_count=len(selected),
            format_name=format_label,
            clamped_warnings=clamped_warnings,
        )
        confirm.connect('closed', lambda d: self._on_batch_confirm_closed(d, selected))
        confirm.present(self)

    def _on_batch_confirm_closed(self, dialog, selected_files):
        """Handle batch confirmation dialog close."""
        if not dialog.is_confirmed():
            return

        current_ids = {id(item) for item in self.batch_file_list.get_all_files()}
        items = [item for item in selected_files if id(item) in current_ids]
        operations = self.batch_operations
        operations.flush_pending_edits()
        offset = operations.get_time_shift_ms() if operations.has_time_shift() else None
        resolution = ((int(operations.res_width_row.get_value()),
                       int(operations.res_height_row.get_value()))
                      if operations.has_resolution_change() else None)
        style_editor = operations.style_props
        has_styles = operations.has_style_props_change()
        assign_style = operations.get_assign_style()
        target_format = operations.get_target_format()
        command = BatchOperationsCommand(
            items,
            offset_ms=offset,
            resolution=resolution,
            target_styles=style_editor.get_target_styles() if has_styles else (),
            style_properties=style_editor.get_checked_props() if has_styles else None,
            assign_style=assign_style,
            target_format=target_format,
        )
        if not command.changed:
            self._show_toast(_("No batch files changed"))
            return
        self.batch_command_manager.execute(command)
        self._refresh_batch_after_change()
        count = command.changed_count
        self._show_toast(
            _("Applied changes to 1 file")
            if count == 1 else _("Applied changes to %d files") % count
        )

    def _on_batch_save_all(self):
        """Save all selected batch files in-place."""
        selected = self.batch_file_list.get_selected_files()
        if selected:
            self._save_batch_items(selected)

    def _on_batch_save_all_as(self):
        """Save all selected batch files to a chosen directory."""
        selected = self.batch_file_list.get_selected_files()
        if not selected:
            return

        # Use folder selection dialog
        folder_dialog = Gtk.FileDialog()
        folder_dialog.set_title(_("Select Output Directory"))

        if self.last_directory:
            folder_dialog.set_initial_folder(Gio.File.new_for_path(self.last_directory))

        folder_dialog.select_folder(self, None, lambda d, r: self._on_batch_save_dir_selected(d, r, selected))

    def _write_batch_save_as_plan(self, plan, target_paths, output_dir):
        """Write planned Save Selected As targets and update batch state."""
        saved = 0
        for item, content in plan:
            dest_path = target_paths[id(item)]
            try:
                item_encoding = getattr(item.document, "encoding", None) or "utf-8"
                atomic_write_text(dest_path, content, item_encoding)
                item.document.modified = False
                item.modified = False
                item.file_path = dest_path
                item.document.file_path = dest_path
                item.notify_changed()
                self._batch_saved_content[id(item)] = content
                saved += 1
            except Exception as e:
                self._show_toast(
                    _("Error saving %(name)s: %(err)s")
                    % {"name": item.filename, "err": str(e)}
                )

        if saved > 0:
            self.batch_file_list.update_ui()
            self._save_last_directory(output_dir)
            self._show_toast(
                _("Saved 1 file to %s") % output_dir
                if saved == 1
                else _("Saved %(count)d files to %(dir)s")
                % {"count": saved, "dir": output_dir}
            )
        self._update_batch_status()
        self._update_batch_action_buttons()
        self._update_undo_redo_buttons()
        self._mark_recovery_dirty()
        self._snapshot_recovery()

    def _on_batch_save_dir_selected(self, dialog, result, selected_files):
        """Handle output directory selection for batch save."""
        try:
            folder = dialog.select_folder_finish(result)
            if not folder:
                return

            output_dir = folder.get_path()
            if not output_dir:
                self._show_error(_("Cannot save to folder: no local file path"))
                return

            # Let the user pick a naming pattern before anything is written.
            rename = BatchRenameDialog(
                self,
                filenames=[item.filename for item in selected_files],
                output_dir=output_dir,
                formats=[item.document.format for item in selected_files],
            )

            def on_rename_closed(rename_dialog):
                if not rename_dialog.is_confirmed():
                    return

                names = rename_dialog.get_output_names()
                target_paths = {
                    id(item): os.path.join(output_dir, filename)
                    for item, filename in zip(selected_files, names)
                }
                try:
                    plan = self._batch_save_plan(
                        selected_files, target_paths=target_paths
                    )
                except (OSError, ValueError, TypeError) as error:
                    self._show_error(_("Cannot save batch changes: %s") % error)
                    return

                collisions = rename_dialog.get_disk_collisions()
                if collisions:
                    preview = ", ".join(collisions[:5])
                    if len(collisions) > 5:
                        preview += f" (+{len(collisions) - 5})"
                    alert = Adw.AlertDialog.new(
                        _("Overwrite Existing Files?"),
                        _("%(count)d file(s) already exist in the destination folder "
                          "and will be overwritten: %(names)s")
                        % {"count": len(collisions), "names": preview},
                    )
                    alert.add_response("cancel", _("Cancel"))
                    alert.add_response("overwrite", _("Overwrite"))
                    alert.set_response_appearance(
                        "overwrite", Adw.ResponseAppearance.DESTRUCTIVE
                    )
                    alert.set_default_response("cancel")
                    alert.set_close_response("cancel")

                    def on_overwrite(_dlg, task):
                        try:
                            if alert.choose_finish(task) == "overwrite":
                                self._write_batch_save_as_plan(
                                    plan, target_paths, output_dir
                                )
                        except Exception:
                            pass

                    alert.choose(self, None, on_overwrite)
                    return

                self._write_batch_save_as_plan(plan, target_paths, output_dir)

            rename.connect('closed', on_rename_closed)
            rename.present(self)

        except Exception:
            pass  # User cancelled

    def _on_about(self, action, param):
        """Show about dialog."""
        about = Adw.AboutDialog(
            application_name="Gsub",
            application_icon="io.github.obaidaalbitar.gsub",
            developer_name="Gsub Contributors",
            version=__version__,
            license_type=Gtk.License.GPL_3_0,
            developers=["Gsub Contributors"],
            comments=_("A modern subtitle editor"),
            website="https://github.com/obaida-albitar/gsub",
            issue_url="https://github.com/obaida-albitar/gsub/issues",
        )
        about.present(self)
    
    def _on_show_shortcuts(self, action, param):
        """Show keyboard shortcuts dialog."""
        shortcuts = build_shortcuts_dialog()
        shortcuts.present(self)
    
    def _on_batch(self, action, param):
        """Navigate to batch operations view."""
        self._navigate_to_batch()

    def _on_convert_to_srt(self, action, param):
        """Convert current document to SRT format."""
        if not self.document:
            self._show_toast(_("No document loaded"))
            return

        if self.document.format == SubtitleFormat.SRT:
            self._show_toast(_("Document is already in SRT format"))
            return

        # Confirm conversion (Adw.AlertDialog — the modern libadwaita API).
        dialog = Adw.AlertDialog.new(
            _("Convert to SRT?"),
            _("Converting to SRT will remove all styling information. This cannot be undone.")
        )
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("convert", _("Convert"))
        dialog.set_response_appearance("convert", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def _on_srt_choose(_dialog, task, _user_data):
            response = dialog.choose_finish(task)
            self._on_convert_response(response, SubtitleFormat.SRT)

        dialog.choose(self, None, _on_srt_choose, None)

    def _on_convert_to_ass(self, action, param):
        """Convert current document to ASS format."""
        if not self.document:
            self._show_toast(_("No document loaded"))
            return

        if self.document.format == SubtitleFormat.ASS:
            self._show_toast(_("Document is already in ASS format"))
            return

        # Confirm conversion
        heading = _("Convert to ASS?")
        if self.document.format in (SubtitleFormat.SRT, SubtitleFormat.VTT):
            body = _("Converting to ASS will add default styling to all subtitles.")
        else:
            body = _("Convert to ASS format?")

        dialog = Adw.AlertDialog.new(heading, body)
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("convert", _("Convert"))
        dialog.set_response_appearance("convert", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("convert")
        dialog.set_close_response("cancel")

        def _on_ass_choose(_dialog, task, _user_data):
            response = dialog.choose_finish(task)
            self._on_convert_response(response, SubtitleFormat.ASS)

        dialog.choose(self, None, _on_ass_choose, None)

    def _on_convert_to_vtt(self, action, param):
        """Convert current document to WebVTT format."""
        if not self.document:
            self._show_toast(_("No document loaded"))
            return

        if self.document.format == SubtitleFormat.VTT:
            self._show_toast(_("Document is already in VTT format"))
            return

        dialog = Adw.AlertDialog.new(
            _("Convert to WebVTT?"),
            _("Converting to WebVTT will simplify ASS/SSA styles into WebVTT formatting.")
            if self.document.format in (SubtitleFormat.ASS, SubtitleFormat.SSA)
            else _("Convert this document to WebVTT (.vtt)?")
        )
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("convert", _("Convert"))
        dialog.set_response_appearance("convert", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("convert")
        dialog.set_close_response("cancel")

        def _on_vtt_choose(_dialog, task, _user_data):
            response = dialog.choose_finish(task)
            self._on_convert_response(response, SubtitleFormat.VTT)

        dialog.choose(self, None, _on_vtt_choose, None)

    def _on_convert_response(self, response, target_format):
        """Handle format conversion confirmation."""
        if response == "convert":
            from gsub.converters import FormatConverter

            self.editor_panel.flush_pending_changes()
            _reset_coalesce(self.command_manager)
            self._close_document_dialogs()
            old_format = self.document.format.value.upper()
            self.document = FormatConverter.convert(self.document, target_format)
            self.command_manager.clear()
            self.editor_panel.clear()

            # Update UI
            self.subtitle_list.set_document(self.document)
            self._reset_playback_highlight()
            style_names = [s.name for s in (self.document.styles or [])] if self.document else []
            self.editor_panel.set_document_context(self.document.format, style_names)
            self._update_format_actions()
            self._update_title()
            self._update_status()

            # Update video player document if available
            if self.video_player:
                self.video_player.set_document(self.document)

            self._document_mutated()

            self._show_toast(
                _("Converted from %(old)s to %(new)s")
                % {"old": old_format, "new": target_format.value.upper()}
            )

            # Suggest saving
            if self.current_file:
                self._show_banner(
                    _("Format converted. Save to preserve changes."),
                    _("Save As"),
                    lambda: self._on_save_as(None, None)
                )
    
    # Widget signal handlers

    def _on_subtitle_selection_changed(self, widget):
        """Keep selection-dependent entry actions, timeline, and search dialog in sync."""
        self._update_selection_actions()
        positions = self.subtitle_list.get_selected_positions()
        if self.video_player and hasattr(self.video_player, "set_selected_positions"):
            self.video_player.set_selected_positions(positions)
        if (self._replace_dialog is not None
                and not getattr(self, "_navigating_replace_match", False)
                and hasattr(self._replace_dialog, "update_selection")):
            self._replace_dialog.update_selection(positions)
        if (getattr(self, "_translation_panel", None) is not None
                and not getattr(self, "_navigating_from_translation_panel", False)
                and self.review_stack.get_visible_child_name() != "translation"):
            self._translation_panel.set_selected_indices(positions)
        if len(positions) != 1 and hasattr(self, "_sync_editor_reference_card"):
            self._sync_editor_reference_card()

    def _on_entry_selected(self, widget, position):
        """Handle subtitle entry selection."""
        if not self.document:
            return
        self.editor_panel.flush_pending_changes()
        _reset_coalesce(self.command_manager)
        positions = self.subtitle_list.get_selected_positions()
        if len(positions) > 1:
            if hasattr(self.editor_panel, "set_multi_entries"):
                entries = [
                    self.document.entries[p]
                    for p in positions
                    if 0 <= p < len(self.document.entries)
                ]
                self.editor_panel.set_multi_entries(entries, positions)
            else:
                self.editor_panel.clear()
                self.editor_panel.set_sensitive(False)
            if hasattr(self, "_sync_editor_reference_card"):
                self._sync_editor_reference_card()
            if self.video_player:
                if hasattr(self.video_player, "set_selected_positions"):
                    self.video_player.set_selected_positions(positions)
                else:
                    self.video_player.set_selected_position(-1)
            return
        if 0 <= position < len(self.document.entries):
            entry = self.document.entries[position]
            self.editor_panel.set_entry(entry, position)
            if hasattr(self, "_sync_editor_reference_card"):
                self._sync_editor_reference_card()
            if self.video_player:
                self.video_player.set_selected_position(position)
        else:
            if hasattr(self, "_sync_editor_reference_card"):
                self._sync_editor_reference_card()
            if self.video_player:
                # Selection lost (e.g. everything unselected): clear the region
                # highlight too.
                self.video_player.set_selected_position(-1)

    def _on_entry_activated(self, _widget, position):
        """Focus the text after Gtk.ListView finishes handling activation."""
        document = self.document

        def focus_text():
            if (self.document is document and self.editor_panel.current_position == position
                    and self.editor_panel.get_mapped()):
                self.editor_panel.focus_text()

        GLib.idle_add(focus_text)

    def _build_rtl_encoding_fix_command(
        self,
        entries: list[tuple[str, str | None]],
    ) -> tuple[ReplaceASSHeaderCommand | None, list[str]]:
        """Build a ReplaceASSHeaderCommand setting Encoding = -1 on any ASS/SSA
        style whose RTL mid-line override tags would otherwise reverse word order
        in libass/mpv.
        """
        if not self.document or self.document.format not in (
            SubtitleFormat.ASS,
            SubtitleFormat.SSA,
        ):
            return None, []

        styles = self.document.styles or []
        styles_to_fix: list[str] = []
        seen: set[str] = set()
        for text, style_name in entries:
            for sname in find_styles_needing_rtl_encoding(
                text, style_name, styles, include_punctuation=True
            ):
                if sname not in seen:
                    seen.add(sname)
                    styles_to_fix.append(sname)

        if not styles_to_fix:
            return None, []

        if styles:
            new_styles = [copy.deepcopy(s) for s in styles]
            changed = False
            for s in new_styles:
                if s.name in seen and s.encoding != -1:
                    s.encoding = -1
                    changed = True
            if not changed:
                return None, []
        else:
            new_styles = [
                ASSStyle(
                    name=sname,
                    fontname=self._preferences.default_font,
                    fontsize=self._preferences.default_fontsize,
                    encoding=-1,
                )
                for sname in styles_to_fix
            ]

        cmd = ReplaceASSHeaderCommand(
            self.document,
            metadata=self.document.metadata,
            aegisub_project_garbage=getattr(
                self.document, "aegisub_project_garbage", {}
            ),
            styles=new_styles,
        )
        return cmd, styles_to_fix

    def _show_rtl_encoding_toast(self, style_names: list[str]) -> None:
        if len(style_names) == 1:
            self._show_toast(
                _("Enabled RTL layout (Encoding = -1) for style “%s”") % style_names[0]
            )
        elif style_names:
            self._show_toast(
                _("Enabled RTL layout (Encoding = -1) for %d styles") % len(style_names)
            )

    def _on_text_changed(self, widget, position, new_text):
        """Handle text change in editor panel with undo coalescing."""
        if not self.document or position < 0:
            return

        from gsub.commands import EditTextCommand

        text_cmd = EditTextCommand(self.document, position, new_text)
        rtl_cmd = None
        rtl_styles: list[str] = []
        if 0 <= position < len(self.document.entries):
            rtl_cmd, rtl_styles = self._build_rtl_encoding_fix_command(
                [(new_text, self.document.entries[position].style)]
            )

        if rtl_cmd is not None:
            _reset_coalesce(self.command_manager)
            self.command_manager.execute(
                CompositeCommand(
                    [text_cmd, rtl_cmd],
                    _("Edit text (enable RTL layout)"),
                )
            )
            self._show_rtl_encoding_toast(rtl_styles)
        else:
            self.command_manager.execute_coalesced(
                text_cmd,
                merge_window_ms=self._preferences.text_undo_coalesce_ms,
            )

        if (
            self._translation_session.is_active
            and 0 <= position < len(self.document.entries)
        ):
            entry = self.document.entries[position]
            orig = self._translation_session.get_original_text(entry, position)
            if orig is not None:
                ekey = self._entry_session_key(entry)
                status = self._translation_session.get_status(entry)
                has_external_ref = self._translation_session.reference_path is not None
                translated_versions = self._translated_text_by_entry.get(ekey)
                if has_external_ref or status != CueStatus.UNTRANSLATED:
                    if new_text == orig:
                        self._translation_session.mark_reverted(entry)
                        self._hide_reference_if_unmeaningful()
                    elif translated_versions and new_text in translated_versions:
                        self._translation_session.mark_translated(entry)
                    else:
                        self._translation_session.mark_edited(entry)
                    self._sync_editor_reference_card()
                elif (
                    not self._has_meaningful_reference()
                    and not self._has_translation_commands_in_history()
                ):
                    # Keep untouched panel snapshot aligned with pre-translation edits.
                    self._translation_session.snapshot_document(
                        self.document, preserve_existing=False
                    )

        self.subtitle_list.refresh_entry(position)
        self._update_title()
        self._document_mutated()
        if self.video_player:
            self.video_player.queue_subtitle_redraw()

    def _on_timing_changed(self, widget, position, start_time, end_time):
        """Handle timing change in editor panel."""
        if not self.document or position < 0:
            return

        _reset_coalesce(self.command_manager)
        cmd = EditTimingCommand(self.document, position, start_time, end_time)
        self.command_manager.execute(cmd)

        self.subtitle_list.refresh_entry(position)
        self._update_title()
        self._document_mutated()
        if self.video_player:
            self.video_player.queue_subtitle_redraw()

    def _on_style_changed(self, widget, position, new_style):
        """Handle style change in editor panel (ASS/SSA only)."""
        if not self.document or position < 0:
            return
        if self.document.format not in (SubtitleFormat.ASS, SubtitleFormat.SSA):
            return

        from gsub.commands import EditStyleCommand

        _reset_coalesce(self.command_manager)
        style_cmd = EditStyleCommand(self.document, position, new_style)
        rtl_cmd = None
        rtl_styles: list[str] = []
        if 0 <= position < len(self.document.entries):
            rtl_cmd, rtl_styles = self._build_rtl_encoding_fix_command(
                [(self.document.entries[position].text, new_style)]
            )
        if rtl_cmd is not None:
            self.command_manager.execute(
                CompositeCommand(
                    [style_cmd, rtl_cmd],
                    _("Change style (enable RTL layout)"),
                )
            )
            self._show_rtl_encoding_toast(rtl_styles)
        else:
            self.command_manager.execute(style_cmd)

        self.subtitle_list.refresh_entry(position)
        self._update_title()
        self._document_mutated()
        if self.video_player:
            self.video_player.queue_subtitle_redraw()

    def _on_position_changed(self, widget, position, margin_l, margin_r, margin_v):
        """Handle position (margin) change in editor panel (ASS/SSA only)."""
        if not self.document or position < 0:
            return
        if self.document.format not in (SubtitleFormat.ASS, SubtitleFormat.SSA):
            return

        from gsub.commands import EditMarginsCommand

        _reset_coalesce(self.command_manager)
        cmd = EditMarginsCommand(self.document, position, margin_l, margin_r, margin_v)
        self.command_manager.execute(cmd)

        # Update video player to reflect position changes
        if self.video_player:
            self.video_player.queue_subtitle_redraw()

        self._update_title()
        self._document_mutated()

    def _on_entry_metadata_changed(self, _widget, position: int, layer: int, actor: str, effect: str):
        """Handle ASS/SSA layer/actor/effect changes from EditorPanel."""
        if not self.document or position < 0:
            return
        if self.document.format not in (SubtitleFormat.ASS, SubtitleFormat.SSA):
            return

        _reset_coalesce(self.command_manager)
        cmd = EditEntryMetadataCommand(
            self.document, position, layer=layer, actor=actor, effect=effect
        )
        self.command_manager.execute(cmd)
        self.subtitle_list.refresh_entry(position)
        self._update_title()
        self._document_mutated()
        if self.video_player:
            self.video_player.queue_subtitle_redraw()

    def _on_multi_style_changed(self, _widget, positions, new_style: str):
        """Handle bulk style changes across multiple selected entries."""
        if not self.document or not positions:
            return
        if self.document.format not in (SubtitleFormat.ASS, SubtitleFormat.SSA):
            return
        from gsub.commands import EditStyleCommand

        valid_positions = [p for p in positions if 0 <= p < len(self.document.entries)]
        cmds = [EditStyleCommand(self.document, p, new_style) for p in valid_positions]
        if not cmds:
            return
        rtl_cmd, rtl_styles = self._build_rtl_encoding_fix_command(
            [(self.document.entries[p].text, new_style) for p in valid_positions]
        )
        if rtl_cmd is not None:
            cmds.append(rtl_cmd)
        _reset_coalesce(self.command_manager)
        cmd = cmds[0] if len(cmds) == 1 else CompositeCommand(cmds, _("Change style"))
        self.command_manager.execute(cmd)
        if rtl_styles:
            self._show_rtl_encoding_toast(rtl_styles)
        for p in valid_positions:
            self.subtitle_list.refresh_entry(p)
        self._update_title()
        self._document_mutated()
        if self.video_player:
            self.video_player.queue_subtitle_redraw()

    def _on_multi_metadata_changed(
        self,
        _widget,
        positions,
        layer: int | None,
        actor: str | None,
        effect: str | None,
    ):
        """Handle bulk layer/actor/effect changes across multiple selected entries."""
        if not self.document or not positions:
            return
        if self.document.format not in (SubtitleFormat.ASS, SubtitleFormat.SSA):
            return
        if layer is None and actor is None and effect is None:
            return
        valid_positions = [p for p in positions if 0 <= p < len(self.document.entries)]
        cmds = []
        for p in valid_positions:
            entry = self.document.entries[p]
            cmds.append(
                EditEntryMetadataCommand(
                    self.document,
                    p,
                    layer=entry.layer if layer is None else layer,
                    actor=entry.actor if actor is None else actor,
                    effect=entry.effect if effect is None else effect,
                )
            )
        if not cmds:
            return
        _reset_coalesce(self.command_manager)
        cmd = cmds[0] if len(cmds) == 1 else CompositeCommand(cmds, _("Edit cue metadata"))
        self.command_manager.execute(cmd)
        for p in valid_positions:
            self.subtitle_list.refresh_entry(p)
        self._update_title()
        self._document_mutated()
        if self.video_player:
            self.video_player.queue_subtitle_redraw()

    def _on_multi_position_changed(
        self,
        _widget,
        positions,
        margin_l: int | None,
        margin_r: int | None,
        margin_v: int | None,
    ):
        """Handle bulk margin changes across multiple selected entries."""
        if not self.document or not positions:
            return
        if self.document.format not in (SubtitleFormat.ASS, SubtitleFormat.SSA):
            return
        if margin_l is None and margin_r is None and margin_v is None:
            return
        valid_positions = [p for p in positions if 0 <= p < len(self.document.entries)]
        cmds = []
        for p in valid_positions:
            entry = self.document.entries[p]
            cmds.append(
                EditMarginsCommand(
                    self.document,
                    p,
                    entry.margin_l if margin_l is None else margin_l,
                    entry.margin_r if margin_r is None else margin_r,
                    entry.margin_v if margin_v is None else margin_v,
                )
            )
        if not cmds:
            return
        _reset_coalesce(self.command_manager)
        cmd = cmds[0] if len(cmds) == 1 else CompositeCommand(cmds, _("Edit margins"))
        self.command_manager.execute(cmd)
        self._update_title()
        self._document_mutated()
        if self.video_player:
            self.video_player.queue_subtitle_redraw()

    # --- Compatibility checking ---

    def _installed_font_names(self) -> list:
        """Sorted installed font family names (cached; rarely changes)."""
        if getattr(self, "_cached_installed_fonts", None) is None:
            self._cached_installed_fonts = sorted(
                f.get_name() for f in PangoCairo.FontMap.get_default().list_families())
        return self._cached_installed_fonts

    def _collect_compat_issues(self) -> list:
        """Collect compatibility issues for ASS/SSA (including fonts) or SRT/VTT."""
        if not self.document:
            return []
        if self.document.format in (SubtitleFormat.ASS, SubtitleFormat.SSA):
            installed = self._installed_font_names()
            issues = validate_document(self.document, installed_fonts=installed)
            issues.extend(collect_glyph_coverage_issues(self.document, installed))
            return issues
        return validate_document(self.document)

    def _is_heavy_document(self, doc=None) -> bool:
        """Return True when the document exceeds the synchronous compat limit."""
        doc = self.document if doc is None else doc
        return doc is not None and len(doc.entries) > _HEAVY_DOC_THRESHOLD

    def _cancel_compat_refresh(self):
        """Cancel any pending timer and invalidate in-flight async validation."""
        self._compat_generation = getattr(self, "_compat_generation", 0) + 1
        source = getattr(self, "_compat_timeout_id", None)
        if source is not None:
            GLib.source_remove(source)
            self._compat_timeout_id = None

    @staticmethod
    def _format_compat_count_text(issues: list) -> str:
        """Format the CompatibilityPanel header summary without building rows."""
        if not issues:
            return _("No compatibility issues found")
        counts = {
            CompatSeverity.ERROR: 0,
            CompatSeverity.WARNING: 0,
            CompatSeverity.INFO: 0,
        }
        for issue in issues:
            counts[issue.severity] += 1
        parts = []
        if counts[CompatSeverity.ERROR]:
            parts.append(_("%d error") % counts[CompatSeverity.ERROR])
        if counts[CompatSeverity.WARNING]:
            parts.append(_("%d warning") % counts[CompatSeverity.WARNING])
        if counts[CompatSeverity.INFO]:
            parts.append(_("%d info") % counts[CompatSeverity.INFO])
        return (_("%d issue(s): ") % len(issues)) + ", ".join(parts)

    def _apply_compat_issues(
        self,
        issues: list,
        *,
        force_panel: bool = False,
        notify: bool = False,
    ):
        """Update compatibility state, header badge, and panel (lazily if hidden)."""
        self.compat_issues = issues
        panel_visible = (
            self.content_stack.get_visible_child_name() == "compatibility"
        )
        if force_panel or panel_visible:
            self.compat_panel.set_issues(self.compat_issues)
            self._compat_panel_dirty = False
        else:
            self.compat_panel.count_label.set_text(
                self._format_compat_count_text(self.compat_issues)
            )
            self._compat_panel_dirty = True
        self._update_compat_button()
        if notify and self.compat_issues:
            self._show_toast(
                _("%d compatibility issue(s) found — see Compatibility view")
                % len(self.compat_issues)
            )

    def _refresh_compat_for_load(self, *, notify: bool = False):
        """Run compatibility validation after opening or restoring a document."""
        if self._is_heavy_document():
            self._cancel_compat_refresh()
            self.compat_issues = []
            self._compat_panel_dirty = True
            self.compat_panel.count_label.set_text(_("Checking compatibility…"))
            self._update_compat_button()
            self._schedule_compat_refresh(delay_ms=0, notify=notify)
        else:
            self._refresh_compat()
            if notify and self.compat_issues:
                self._show_toast(
                    _("%d compatibility issue(s) found — see Compatibility view")
                    % len(self.compat_issues)
                )

    def _schedule_compat_refresh(self, delay_ms: int = 400, *, notify: bool = False):
        """Debounce and dispatch heavy-document compatibility validation."""
        self._cancel_compat_refresh()
        gen = self._compat_generation
        doc = self.document
        if doc is None:
            self._apply_compat_issues([], force_panel=False, notify=False)
            return
        if delay_ms <= 0:
            self._run_compat_async(doc, gen, notify=notify)
            return

        def _fire():
            self._compat_timeout_id = None
            if gen != self._compat_generation or self.document is not doc:
                return GLib.SOURCE_REMOVE
            self._run_compat_async(doc, gen, notify=notify)
            return GLib.SOURCE_REMOVE

        self._compat_timeout_id = GLib.timeout_add(delay_ms, _fire)

    def _run_compat_async(
        self,
        doc: SubtitleDocument,
        gen: int,
        *,
        notify: bool = False,
    ):
        """Run pure-Python validation on a daemon thread and finish on idle."""
        is_ass = doc.format in (SubtitleFormat.ASS, SubtitleFormat.SSA)
        installed = list(self._installed_font_names()) if is_ass else None
        snapshot = SubtitleDocument(
            format=doc.format,
            entries=list(doc.entries),
            styles=list(doc.styles),
            metadata=dict(doc.metadata),
        )

        def _deliver(issues):
            if gen != self._compat_generation or self.document is not doc:
                return GLib.SOURCE_REMOVE
            if is_ass and installed is not None:
                # PangoCairo glyph coverage must run on the GTK main thread (~1 ms).
                issues.extend(collect_glyph_coverage_issues(doc, installed))
            self._apply_compat_issues(issues, force_panel=False, notify=notify)
            return GLib.SOURCE_REMOVE

        def _worker():
            try:
                issues = validate_document(
                    snapshot, installed_fonts=installed, cache_key=doc
                )
            except Exception:
                logger.exception("Background compatibility validation failed")
                return
            GLib.idle_add(_deliver, issues)

        threading.Thread(
            target=_worker, name="gsub-compat-validate", daemon=True
        ).start()

    def _refresh_compat(self):
        """Recompute compatibility issues synchronously and push them to the panel."""
        self._cancel_compat_refresh()
        issues = self._collect_compat_issues()
        self._apply_compat_issues(issues, force_panel=True)

    def _on_compat_issue_selected(self, position: int):
        """Jump back to the editor and select the affected cue."""
        if self.content_stack.get_visible_child_name() == "compatibility":
            self.content_stack.set_visible_child_name("main")
            self._update_compat_button()
            self._update_title_area()
            self._update_document_actions()
            self._update_undo_redo_buttons()
        self._select_issue_entry(position)

    def _apply_compat_fix(self, issue: CompatIssue):
        """Apply an automatic fix for a compatibility issue (undoable)."""
        if not self.document or not issue.fix:
            return
        if self.document.format not in (SubtitleFormat.ASS, SubtitleFormat.SSA):
            self._show_toast(_("Automatic fixes are only available for ASS/SSA files"))
            return

        fix = issue.fix
        kind = fix.get("kind")
        cmds = []

        if kind == "color":
            style_name = fix.get("style") or ""
            style = (self.document.get_style_by_name(style_name)
                     if style_name else None)
            if style is None:
                self._show_toast(_("Could not determine the style for this fix."))
                return
            field = fix.get("field")
            if field not in COLOR_FIELD_ATTR.values():
                self._show_toast(_("Could not determine the field for this fix."))
                return
            new_styles = [copy.deepcopy(s) for s in self.document.styles]
            for s in new_styles:
                if s.name == style_name:
                    setattr(s, field, fix_color(fix, style))
            cmds.append(ReplaceASSHeaderCommand(
                self.document,
                metadata=self.document.metadata,
                aegisub_project_garbage=getattr(
                    self.document, 'aegisub_project_garbage', {}),
                styles=new_styles,
            ))
            self._show_toast(_("Fixed: color corrected"))

        elif kind == "spacing":
            style_name = fix.get("style")
            if style_name:
                new_styles = [copy.deepcopy(s) for s in self.document.styles]
                style_changed = False
                for s in new_styles:
                    if s.name == style_name and s.spacing != 0.0:
                        s.spacing = 0.0
                        style_changed = True
                if style_changed:
                    cmds.append(ReplaceASSHeaderCommand(
                        self.document,
                        metadata=self.document.metadata,
                        aegisub_project_garbage=getattr(
                            self.document, 'aegisub_project_garbage', {}),
                        styles=new_styles,
                    ))
                # Also strip any per-entry \fsp overrides that break joining.
                for pos, entry in enumerate(self.document.entries):
                    if entry.style == style_name and "\\fsp" in entry.text.lower():
                        new_text = strip_fsp(entry.text)
                        if new_text != entry.text:
                            cmds.append(EditTextCommand(
                                self.document, pos, new_text))
            else:
                target_idx = (
                    issue.entry_index
                    if issue.entry_index is not None
                    else fix.get("entry_index")
                )
                if target_idx is None:
                    self._show_toast(_("Could not determine the style for this fix."))
                    return
                for pos, entry in enumerate(self.document.entries):
                    if entry.index == target_idx and "\\fsp" in entry.text.lower():
                        new_text = strip_fsp(entry.text)
                        if new_text != entry.text:
                            cmds.append(EditTextCommand(
                                self.document, pos, new_text))
                        break
            if not cmds:
                self._show_toast(_("Nothing to fix"))
                return
            self._show_toast(_("Fixed: spacing set to 0"))

        elif kind == "blur":
            found = next(
                ((pos, e) for pos, e in enumerate(self.document.entries)
                 if e.index == fix.get("entry_index")),
                None,
            )
            if found is None:
                self._show_toast(_("Could not find the subtitle for this fix."))
                return
            pos, entry = found
            new_text = clamp_blur(entry.text)
            if new_text == entry.text:
                self._show_toast(_("Nothing to fix"))
                return
            cmds.append(EditTextCommand(self.document, pos, new_text))
            self._show_toast(_("Fixed: \\blur clamped"))

        elif kind == "encoding":
            style_name = fix.get("style") or ""
            target_encoding = fix.get("encoding", -1)
            if not style_name:
                self._show_toast(_("Could not determine the style for this fix."))
                return
            style = self.document.get_style_by_name(style_name)
            if style is None:
                if self.document.styles:
                    self._show_toast(_("Could not determine the style for this fix."))
                    return
                new_styles = [
                    ASSStyle(
                        name=style_name,
                        fontname=self._preferences.default_font,
                        fontsize=self._preferences.default_fontsize,
                        encoding=target_encoding,
                    )
                ]
            else:
                if style.encoding == target_encoding:
                    self._show_toast(_("Nothing to fix"))
                    return
                new_styles = [copy.deepcopy(s) for s in self.document.styles]
                for s in new_styles:
                    if s.name == style_name:
                        s.encoding = target_encoding
            cmds.append(ReplaceASSHeaderCommand(
                self.document,
                metadata=self.document.metadata,
                aegisub_project_garbage=getattr(
                    self.document, 'aegisub_project_garbage', {}),
                styles=new_styles,
            ))
            if target_encoding == -1:
                self._show_toast(_("Fixed: encoding set to -1 (Unicode / Auto BiDi)"))
            else:
                self._show_toast(_("Fixed: encoding set to %d") % target_encoding)

        else:
            self._show_toast(_("No automatic fix available for this issue."))
            return

        if not cmds:
            return
        _reset_coalesce(self.command_manager)
        command = cmds[0] if len(cmds) == 1 else CompositeCommand(
            cmds, _("Fix compatibility issue"))
        before_texts = (
            {self._entry_session_key(e): e.text for e in self.document.entries}
            if self.document is not None and self._translation_session.is_active
            else None
        )
        self.command_manager.execute(command)
        self._reconcile_translation_session_after_history(
            before_texts, from_history=False
        )
        self.document.modified = True
        self.subtitle_list.refresh(preserve_selection=True)
        self._update_editor_after_change()
        self._update_title()
        self._document_mutated()
        self._refresh_video_preview()

    def _apply_all_compat_fixes(self):
        """Apply all automatically fixable compatibility issues in one undo step."""
        if not self.document:
            return
        if self.document.format not in (SubtitleFormat.ASS, SubtitleFormat.SSA):
            self._show_toast(_("Automatic fixes are only available for ASS/SSA files"))
            return

        fixable = [issue for issue in getattr(self, "compat_issues", []) if issue.fix]
        if not fixable:
            self._show_toast(_("No automatic fixes available"))
            return

        new_styles = [copy.deepcopy(s) for s in self.document.styles]
        styles_dirty = False
        text_updates: dict[int, str] = {}
        entry_by_index = {e.index: (i, e) for i, e in enumerate(self.document.entries)}

        for issue in fixable:
            fix = issue.fix
            kind = fix.get("kind")
            if kind == "color":
                style_name = fix.get("style") or ""
                field = fix.get("field")
                if not style_name or field not in COLOR_FIELD_ATTR.values():
                    continue
                for s in new_styles:
                    if s.name == style_name:
                        fixed_val = fix_color(fix, s)
                        if getattr(s, field) != fixed_val:
                            setattr(s, field, fixed_val)
                            styles_dirty = True
            elif kind == "spacing":
                style_name = fix.get("style")
                if style_name:
                    for s in new_styles:
                        if s.name == style_name and s.spacing != 0.0:
                            s.spacing = 0.0
                            styles_dirty = True
                    for idx, entry in enumerate(self.document.entries):
                        if entry.style == style_name:
                            current_text = text_updates.get(idx, entry.text)
                            if "\\fsp" in current_text.lower():
                                cleaned = strip_fsp(current_text)
                                if cleaned != current_text:
                                    text_updates[idx] = cleaned
                else:
                    target_idx = (
                        issue.entry_index
                        if issue.entry_index is not None
                        else fix.get("entry_index")
                    )
                    found = entry_by_index.get(target_idx)
                    if found is not None:
                        idx, entry = found
                        current_text = text_updates.get(idx, entry.text)
                        if "\\fsp" in current_text.lower():
                            cleaned = strip_fsp(current_text)
                            if cleaned != current_text:
                                text_updates[idx] = cleaned
            elif kind == "blur":
                found = entry_by_index.get(fix.get("entry_index"))
                if found is None:
                    continue
                idx, entry = found
                current_text = text_updates.get(idx, entry.text)
                clamped = clamp_blur(current_text)
                if clamped != current_text:
                    text_updates[idx] = clamped
            elif kind == "encoding":
                style_name = fix.get("style") or ""
                target_encoding = fix.get("encoding", -1)
                if not style_name:
                    continue
                if not new_styles:
                    new_styles.append(
                        ASSStyle(
                            name=style_name,
                            fontname=self._preferences.default_font,
                            fontsize=self._preferences.default_fontsize,
                            encoding=target_encoding,
                        )
                    )
                    styles_dirty = True
                else:
                    for s in new_styles:
                        if s.name == style_name and s.encoding != target_encoding:
                            s.encoding = target_encoding
                            styles_dirty = True

        cmds = []
        if styles_dirty:
            cmds.append(ReplaceASSHeaderCommand(
                self.document,
                metadata=self.document.metadata,
                aegisub_project_garbage=getattr(
                    self.document, 'aegisub_project_garbage', {}),
                styles=new_styles,
            ))
        for idx, updated_text in sorted(text_updates.items()):
            cmds.append(EditTextCommand(self.document, idx, updated_text))

        if not cmds:
            self._show_toast(_("Nothing to fix"))
            return

        _reset_coalesce(self.command_manager)
        command = cmds[0] if len(cmds) == 1 else CompositeCommand(
            cmds, _("Fix all compatibility issues"))
        before_texts = (
            {self._entry_session_key(e): e.text for e in self.document.entries}
            if self.document is not None and self._translation_session.is_active
            else None
        )
        self.command_manager.execute(command)
        self._reconcile_translation_session_after_history(
            before_texts, from_history=False
        )
        self.document.modified = True
        self.subtitle_list.refresh(preserve_selection=True)
        self._update_editor_after_change()
        self._update_title()
        self._document_mutated()
        self._refresh_video_preview()
        self._show_toast(_("Applied all automatic fixes"))

    # Video player handlers

    def _refresh_video_preview(self):
        """Ask the video player to reload the editor subtitle (debounced)."""
        if self.video_player:
            self.video_player.queue_subtitle_redraw()

    def _on_open_video(self, action, param):
        """Open a video file."""
        dialog = Gtk.FileDialog()
        dialog.set_title(_("Open Video File"))
        
        # Set up file filters for video files
        filters = Gio.ListStore.new(Gtk.FileFilter)
        
        filter_video = Gtk.FileFilter()
        filter_video.set_name(_("Video Files"))
        filter_video.add_mime_type("video/*")
        filter_video.add_pattern("*.mp4")
        filter_video.add_pattern("*.mkv")
        filter_video.add_pattern("*.avi")
        filter_video.add_pattern("*.webm")
        filter_video.add_pattern("*.mov")
        filter_video.add_pattern("*.wmv")
        filter_video.add_pattern("*.flv")
        filters.append(filter_video)
        
        filter_all = Gtk.FileFilter()
        filter_all.set_name(_("All Files"))
        filter_all.add_pattern("*")
        filters.append(filter_all)
        
        dialog.set_filters(filters)
        dialog.set_default_filter(filter_video)
        
        if self.last_directory:
            dialog.set_initial_folder(Gio.File.new_for_path(self.last_directory))
        dialog.open(self, None, self._on_open_video_response)
    
    def _on_open_video_response(self, dialog, result):
        """Handle video file open dialog response."""
        try:
            file = dialog.open_finish(result)
            if file:
                file_path = file.get_path()
                if file_path:
                    self.load_video_path(file_path)
                    self._save_last_directory(os.path.dirname(file_path))
        except Exception:
            pass  # User cancelled

    def open_video(self, gfile: Gio.File):
        """Open a video file, e.g. passed on the command line or via "Open With".

        Falls back to an error when the file has no local path (e.g. a URI).
        """
        file_path = gfile.get_path() if gfile is not None else None
        if not file_path:
            self._show_error(_("Cannot open video: no local file path"))
            return
        self.load_video_path(file_path)

    # --- Drag and drop --------------------------------------------------------

    @staticmethod
    def _is_video_file(gfile) -> bool:
        """Return True when the file's content type is a video type.

        Any failure to query the content type falls back to "not a video" so
        the file is still opened through the regular subtitle path. Mirrors
        ``GsubApplication._is_video_file`` in main.py.
        """
        try:
            info = gfile.query_info(
                Gio.FILE_ATTRIBUTE_STANDARD_CONTENT_TYPE,
                Gio.FileQueryInfoFlags.NONE,
                None,
            )
            return is_video_content_type(
                info.get_attribute_string(Gio.FILE_ATTRIBUTE_STANDARD_CONTENT_TYPE))
        except Exception:
            return False

    def _partition_files(self, files):
        """Split Gio.Files into (videos, others) in a single pass."""
        videos = []
        others = []
        for gfile in files:
            if self._is_video_file(gfile):
                videos.append(gfile)
            else:
                others.append(gfile)
        return videos, others

    def _attach_file_drop_target(self, widget, callback):
        """Let ``widget`` accept files dragged in from a file manager."""
        target = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        target.connect('drop', callback)
        widget.add_controller(target)

    def _on_editor_files_drop(self, target, value, x, y):
        """Open dragged files in the editor: the first subtitle becomes the
        document, the first video loads into the player."""
        files = value.get_files() if value is not None else []
        videos, others = self._partition_files(files)

        def _open_videos():
            if videos:
                self.open_video(videos[0])
                if len(videos) > 1:
                    self._show_toast(_("Only the first video was opened"))

        if others:
            self.open_file(others[0], on_opened=_open_videos if videos else None)
            if len(others) > 1:
                self._show_toast(_("Only the first subtitle was opened"))
        elif videos:
            _open_videos()
        return True

    def _on_batch_files_drop(self, target, value, x, y):
        """Add dragged subtitle files to the batch list."""
        files = value.get_files() if value is not None else []
        videos, subtitles = self._partition_files(files)

        if videos:
            self._show_toast(_("Videos cannot be added in batch mode"))
        if subtitles:
            self._add_batch_files(subtitles)
        return True

    def load_video_path(self, file_path: str):
        """Load a video into the player and reveal the video pane.

        Shared by the file chooser response and :meth:`open_video`. The
        player's ``tracks-ready`` signal (emitted once mpv has parsed the
        track list) opens the track-selection dialog when the layout needs a
        user decision, replacing the old timeout-based checks.

        Navigates to the editor view first so a video opened via "Open With"
        (cold start on the home view) actually shows the player.
        """
        self._navigate_to_editor()
        self.current_video_file = file_path
        self.video_player.load_video(file_path)
        if hasattr(self, "home_screen"):
            self._record_recent_file(file_path, "video")
        self._update_selection_actions()

        # Show video player if hidden
        if not self.video_visible:
            self.video_visible = True
            self.video_container.set_visible(True)
            self.video_button.set_active(True)
            # Expand the paned to show video player
            self.right_paned.set_position(300)

        self._show_toast(_("Loaded video: %s") % os.path.basename(file_path))

    def _on_media_error(self, _player, message: str):
        """Report playback/demux errors emitted by VideoPlayerWidget."""
        self._show_error(message or _("Media playback error"))

    def _on_tracks_ready(self, player):
        """Show the unified track dialog once the player parsed the tracks.

        No dialog is shown for the common layout of a single audio track and
        no embedded subtitles (see :func:`should_show_track_dialog`).
        """
        audio_tracks, subtitle_tracks = self.video_player.get_available_tracks()
        if not should_show_track_dialog(len(audio_tracks), len(subtitle_tracks)):
            return
        self._show_track_selection_dialog()

    def _show_track_selection_dialog(self):
        """Show the track selection dialog (single constructor site).

        Used both automatically (via ``tracks-ready`` after loading a video)
        and manually (the ``win.select-tracks`` action).
        """
        audio_tracks, subtitle_tracks = self.video_player.get_available_tracks()

        track_dialog = TrackSelectionDialog(
            self,
            audio_tracks,
            subtitle_tracks,
            self.video_player.current_audio_track,
            self.video_player.current_subtitle_track
        )
        track_dialog.connect("tracks-selected", self._on_tracks_selected)
        track_dialog.present(self)
    
    def _on_toggle_video(self, action, param):
        """Toggle video player visibility."""
        self.video_button.set_active(not self.video_button.get_active())

    def _on_play_pause(self, action, param):
        """Toggle video playback (Space)."""
        if self.current_video_file:
            self.video_player.toggle_play_pause()

    def _on_go_to_time(self, action, param):
        """Edit the playback position without changing subtitle timing."""
        if not self.current_video_file:
            self._show_toast(_("Open a video first"))
            return
        self._navigate_to_editor()
        if not self.video_visible:
            self.video_button.set_active(True)
        if not self.video_player.show_timestamp_navigation():
            self._show_toast(_("Wait for the video player to finish loading"))

    # Precise navigation on the timeline (all guarded on a loaded video).

    def _nudge_video(self, seconds: float):
        """Exact-seek relative to the current position (clamped at 0)."""
        if not self.current_video_file:
            return
        target = self.video_player.get_position() + seconds
        self.video_player.seek(max(0.0, target))

    def _on_seek_nudge_back(self, action, param):
        """Nudge 0.1 s back (Left)."""
        self._nudge_video(-0.1)

    def _on_seek_nudge_forward(self, action, param):
        """Nudge 0.1 s forward (Right)."""
        self._nudge_video(0.1)

    def _on_seek_nudge_back_large(self, action, param):
        """Jump 5 s back (Shift+Left)."""
        self._nudge_video(-5.0)

    def _on_seek_nudge_forward_large(self, action, param):
        """Jump 5 s forward (Shift+Right)."""
        self._nudge_video(5.0)

    def _on_frame_step(self, action, param):
        """Advance one frame (period)."""
        if self.current_video_file:
            self.video_player.frame_step(back=False)

    def _on_frame_back_step(self, action, param):
        """Go back one frame (comma)."""
        if self.current_video_file:
            self.video_player.frame_step(back=True)

    def _on_seek_to_selection(self, action, param):
        """Jump to the selected subtitle's start (Ctrl+J)."""
        if not self.current_video_file:
            return
        position = self.subtitle_list.get_selected_position()
        if (position < 0 or not self.document
                or position >= len(self.document.entries)):
            self._show_toast(_("No subtitle selected"))
            return
        start_ms = self.document.entries[position].start_time.total_milliseconds
        self.video_player.seek(start_ms / 1000.0)

    # --- Playback <-> subtitle list sync ---------------------------------

    def _reset_playback_highlight(self):
        """Forget the highlight cache after the document was replaced."""
        self._active_highlight = -1
        self._last_highlight_time = 0

    def _on_player_position_changed(self, player, position):
        """Highlight the entry under the playhead (throttled).

        A pure lookup (binary search) runs at most every ~300 ms; the list is
        only touched when the active position actually changed.
        """
        now = GLib.get_monotonic_time()
        if now - self._last_highlight_time < _HIGHLIGHT_INTERVAL_US:
            return
        self._last_highlight_time = now
        entries = self.document.entries if self.document else []
        position_index = active_entry_at(entries, position)
        if position_index != self._active_highlight:
            self._active_highlight = position_index
            self.subtitle_list.highlight_active(position_index)

    # --- Timeline region interactions --------------------------------------

    def _on_region_adjusted(self, player, position, start_ms, end_ms):
        """Commit a region drag on the timeline as an undoable timing edit.

        Mirrors :meth:`_on_timing_changed` (same command and refresh
        sequence) and additionally refreshes the timeline's regions
        immediately instead of waiting for the debounced subtitle redraw.
        """
        if (
            _is_window_translating(self)
            or not self.document
            or not (0 <= position < len(self.document.entries))
        ):
            return
        self.editor_panel.flush_pending_changes()
        entry = self.document.entries[position]
        if (entry.start_time.total_milliseconds == start_ms
                and entry.end_time.total_milliseconds == end_ms):
            return  # no-op: nothing moved

        _reset_coalesce(self.command_manager)
        cmd = EditTimingCommand(
            self.document, position,
            TimeCode.from_milliseconds(start_ms),
            TimeCode.from_milliseconds(end_ms),
        )
        self.command_manager.execute(cmd)

        self.subtitle_list.refresh_entry(position)
        if self.editor_panel.current_position == position:
            self.editor_panel.set_entry(entry, position)
        self._update_title()
        self._document_mutated()
        if self.video_player:
            self.video_player.queue_subtitle_redraw()
            self.video_player.refresh_timeline_regions()

    def _on_regions_adjusted(self, _player, updates):
        """Commit a multi-cue timeline drag as one composite undoable edit."""
        if _is_window_translating(self) or not self.document or not updates:
            return
        self.editor_panel.flush_pending_changes()
        cmds = []
        changed_positions = []
        for position, start_ms, end_ms in updates:
            if not (0 <= position < len(self.document.entries)):
                continue
            entry = self.document.entries[position]
            if (entry.start_time.total_milliseconds == start_ms
                    and entry.end_time.total_milliseconds == end_ms):
                continue
            cmds.append(EditTimingCommand(
                self.document, position,
                TimeCode.from_milliseconds(start_ms),
                TimeCode.from_milliseconds(end_ms),
            ))
            changed_positions.append(position)
        if not cmds:
            return
        _reset_coalesce(self.command_manager)
        command = cmds[0] if len(cmds) == 1 else CompositeCommand(
            cmds, _("Adjust subtitle timings"))
        self.command_manager.execute(command)
        for pos in changed_positions:
            self.subtitle_list.refresh_entry(pos)
        self._update_editor_after_change()
        self._update_title()
        self._document_mutated()
        if self.video_player:
            self.video_player.queue_subtitle_redraw()
            self.video_player.refresh_timeline_regions()

    def _create_cue_with_range(self, start_ms: int, end_ms: int):
        """Create and select a cue spanning ``[start_ms, end_ms]`` sorted by start time."""
        if _is_window_translating(self) or not self.document:
            return
        self.editor_panel.flush_pending_changes()
        _reset_coalesce(self.command_manager)
        step_ms = step_ms_for_format(self.document.format)
        q_start = quantize_ms(max(0, start_ms), step_ms)
        q_end = quantize_ms(max(q_start + max(step_ms, 200), end_ms), step_ms)

        insert_pos = len(self.document.entries)
        for i, existing in enumerate(self.document.entries):
            if existing.start_time.total_milliseconds > q_start:
                insert_pos = i
                break

        is_ass = self.document.format in (SubtitleFormat.ASS, SubtitleFormat.SSA)
        default_style = (
            (self.document.styles[0].name if self.document.styles else "Default")
            if is_ass
            else None
        )
        entry = SubtitleEntry(
            index=insert_pos + 1,
            start_time=TimeCode.from_milliseconds(q_start),
            end_time=TimeCode.from_milliseconds(q_end),
            text="",
            style=default_style,
        )
        cmd = AddEntryCommand(self.document, entry, insert_pos)
        self.command_manager.execute(cmd)
        self.subtitle_list.entries_inserted(insert_pos, 1)
        self.subtitle_list.select_entry(insert_pos)
        self._update_title()
        self._update_status()
        self._document_mutated()
        self._refresh_video_preview()
        self._show_toast(_("Subtitle added"))

    def _on_region_created(self, _player, start_ms: int, end_ms: int):
        """Create a new cue from a Shift+drag span on the timeline."""
        if _is_window_translating(self):
            return
        self._create_cue_with_range(start_ms, end_ms)

    def _on_create_cue_at_playhead(self, _action, _param):
        """Create a 2-second cue starting at the current video playhead."""
        if not self.document or not self.current_video_file:
            return
        start_ms = max(0, round(self.video_player.get_position() * 1000))
        end_ms = start_ms + 2000
        duration = getattr(self.video_player, "_duration", 0) or 0
        if duration > 0:
            dur_ms = round(duration * 1000)
            if end_ms > dur_ms and dur_ms > start_ms + 200:
                end_ms = dur_ms
        self._create_cue_with_range(start_ms, end_ms)

    def _on_region_selected(self, player, position):
        """A region was Ctrl+clicked on the timeline: select that entry.

        Routes through the subtitle list so the existing selection path runs
        (editor panel update and the region highlight feedback loop).
        """
        if not self.document or not (0 <= position < len(self.document.entries)):
            return
        self.subtitle_list.select_entry(position)
    
    def _on_video_toggle(self, button):
        """Handle video player toggle button."""
        self.video_visible = button.get_active()
        self.video_container.set_visible(self.video_visible)
        
        if self.video_visible:
            # Expand the paned to show video player (300px default)
            if self.right_paned.get_position() == 0:
                self.right_paned.set_position(300)
            
            if not self.current_video_file:
                # Prompt to open video if none loaded
                GLib.idle_add(lambda: self._on_open_video(None, None))
        else:
            # Collapse the paned when hiding video
            self.right_paned.set_position(0)
    
    def _on_select_tracks(self, action, param):
        """Manually open track selection dialog."""
        if not self.current_video_file:
            self._show_toast(_("No video loaded"))
            return

        has_audio, has_subtitles = self.video_player.has_embedded_tracks()

        if not has_audio and not has_subtitles:
            self._show_toast(_("No embedded tracks found in video"))
            return

        self._show_track_selection_dialog()

    def _on_tracks_selected(self, dialog, audio_track, subtitle_track):
        """Handle track selection from the unified track dialog.

        Applies the audio/subtitle selection to the player and, when the
        dialog's extract switch was enabled, extracts the chosen subtitle
        track into the editor instead of just showing it in the video.
        """
        # Read the extract switch before closing (the dialog may be torn down).
        wants_extract = dialog.get_extract_selected()
        dialog.close()

        # Set audio track (can be changed independently)
        if audio_track >= 0:
            self.video_player.set_audio_track(audio_track)
            self._show_toast(_("Audio track %d selected") % audio_track)
        elif audio_track == -1:
            self.video_player.set_audio_track(-1)
            self._show_toast(_("Audio muted"))

        if subtitle_track >= 0:
            if wants_extract:
                # Extract the chosen track for editing; its completion handler
                # disables the embedded track before loading the external file.
                self._extract_and_load_subtitle(subtitle_track)
            else:
                # View only - the embedded track stays enabled in the player
                self.video_player.set_subtitle_track(subtitle_track)
        elif subtitle_track == -1:
            # Disable embedded subtitles
            self.video_player.set_subtitle_track(-1)
            self._show_toast(_("Using external subtitles"))
    
    def _extract_and_load_subtitle(self, track_index):
        """Protect edits before replacing them with an extracted track."""
        self._request_document_replacement(
            lambda: self._extract_and_load_subtitle_now(track_index))

    def _extract_and_load_subtitle_now(self, track_index):
        """Extract a subtitle track and load it for editing.

        *track_index* is the mpv subtitle track id returned by the selection
        dialog, not a list position.
        """
        # Get track info
        audio_tracks, subtitle_tracks = self.video_player.get_available_tracks()

        # Resolve the mpv track id to its position in the track list.
        pos = next(
            (i for i, t in enumerate(subtitle_tracks) if t.get("id") == track_index),
            None,
        )
        if pos is None:
            self._show_toast(_("Invalid track index"))
            return

        track_info = subtitle_tracks[pos]
        track_name = track_info.get('title') or (_("Track %d") % (pos + 1))
        language = track_info.get('language', 'unknown')

        # Detect the source format so the temp file keeps the correct extension
        # (e.g. .ass for ASS/SSA tracks) and styles are preserved.
        fmt = self.video_player.subtitle_track_format(track_index) or 'srt'
        suffix = EXTENSION_FOR_FORMAT.get(fmt, '.srt')

        # Create temp file for extraction
        import tempfile
        temp_fd, temp_path = tempfile.mkstemp(suffix=suffix, prefix=f'subtitle_{language}_')
        os.close(temp_fd)

        # Show progress toast
        self._show_toast(_("Extracting '%s'…") % track_name)

        def _cleanup_temp():
            try:
                os.remove(temp_path)
            except OSError:
                pass

        # Extract subtitle
        def on_extract_complete(success, error_msg, format_=None):
            if success:
                # HTML stripping is only meaningful for SRT. For ASS/SSA the
                # override codes ({...}) and \N line breaks are part of the
                # styling and must be preserved.
                if format_ == 'srt':
                    try:
                        self._clean_subtitle_html(temp_path)
                    except Exception as e:
                        logger.info(f"Warning: Failed to clean HTML: {e}")

                def load_extracted():
                    try:
                        if not self._open_file_now(
                            Gio.File.new_for_path(temp_path),
                            record_recent=False,
                            update_last_dir=False,
                        ):
                            return False
                        self.video_player.set_subtitle_track(-1)
                        # Extraction is a new unsaved document, not a saved file
                        # in /tmp. Save must ask for a durable destination.
                        self.current_file = self.document.file_path = None
                        self._raw_file_bytes = None
                        self.document.modified = True
                        self._update_title()
                        self._update_document_actions()
                        self._mark_recovery_dirty()
                        self._snapshot_recovery()
                        self._show_toast(_("Loaded extracted subtitles: %s") % track_name)
                        return True
                    finally:
                        _cleanup_temp()

                # Extraction is asynchronous; protect edits made while it ran.
                self._request_document_replacement(
                    load_extracted,
                    on_decline=_cleanup_temp,
                )
            else:
                self._show_toast(_("Extraction failed: %s") % error_msg)
                _cleanup_temp()

        # Start extraction
        self.video_player.extract_subtitle_track(track_index, temp_path, on_extract_complete)

    def _clean_subtitle_html(self, subtitle_path):
        r"""Remove HTML/font tags and fix ASS format issues from subtitle file.
        
        Many subtitle tracks contain HTML formatting tags like <font>, <b>, <i>
        which cause issues when displayed in Gtk labels expecting Pango markup.
        This function strips those tags while preserving the text content.
        
        Also handles ASS format conversion issues where newlines are represented
        as literal \N strings instead of actual newlines.
        """
        try:
            with open(subtitle_path, 'rb') as f:
                content = decode_subtitle_text(f.read())
            
            content = SRT_BREAK_RE.sub("\n", content)
            content = SRT_TAG_RE.sub("", content)
            
            # Fix ASS format newlines: backslash-N should be actual newlines in SRT
            content = content.replace(r'\N', '\n')
            
            # Remove ASS drawing commands and other special codes
            # Curly braces with any content - ASS/SSA override codes
            content = re.sub(r'\{[^}]*\}', '', content)
            
            # Fix lines that have only one word (likely formatting issue)
            # This can happen with ASS subtitles that use special positioning
            # We'll try to merge lines that seem too short
            lines = content.split('\n')
            fixed_lines = []
            i = 0
            while i < len(lines):
                line = lines[i]
                # If line is a subtitle text line (not number, not timestamp, not empty)
                if line.strip() and not line.strip().isdigit() and '-->' not in line:
                    # Check if it's suspiciously short (single word)
                    if len(line.strip().split()) == 1 and i + 1 < len(lines):
                        # Look ahead to see if next line is also short text
                        next_line = lines[i + 1]
                        if next_line.strip() and not next_line.strip().isdigit() and '-->' not in next_line:
                            # Merge with next line
                            fixed_lines.append(line.rstrip() + ' ' + next_line.lstrip())
                            i += 2
                            continue
                fixed_lines.append(line)
                i += 1
            
            content = '\n'.join(fixed_lines)
            
            # Write cleaned content back
            with open(subtitle_path, 'w', encoding='utf-8') as f:
                f.write(content)
            
            logger.info(f"Cleaned and fixed formatting in {subtitle_path}")
        except Exception as e:
            logger.info(f"Error: {e}")
            raise
