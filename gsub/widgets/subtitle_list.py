"""
Subtitle list view widget.

Displays all subtitle entries in a scrollable list with selection support.
Uses Gtk.ListView for efficient virtualization with large datasets.

Structural operations (insert/remove/move) update the Gio.ListStore
incrementally instead of rebuilding it, and field changes are pushed to
bound rows through a lightweight ``changed`` signal (skipped for unbound
items), so editing and loading stay responsive on very long subtitle files.
A search bar above the list (Ctrl+F) highlights matches and jumps between them.
"""

import logging
import re

import gi

gi.require_version('Gtk', '4.0')

from gi.repository import Gtk, GObject, Gio, Gdk, GLib
from gsub.models import SubtitleDocument, SubtitleFormat
from gsub.parsers.ass_tags import parse_override_block
from gsub.quality import visible_text as _visible_text
from gsub.resources import get_translator, template_resource_path

_ = get_translator()

logger = logging.getLogger(__name__)

# Subtitle text is truncated to this many characters for the row title.
DISPLAY_TEXT_LIMIT = 120
# Placeholder shown in the list row for ASS vector-drawing-only events.
DRAWING_PLACEHOLDER = "[Drawing]"

# Quick pre-check for positive ASS drawing scale tags (\p1, \p2, ...).
# Avoids scanning override bodies that only use \pos, \pbo, or \p0.
_DRAWING_HINT_RE = re.compile(r'\\[pP]\s*[+-]?[0.]*[1-9]')
# Top-level \p<number> or \r reset tags inside an override block body once
# parenthesized arguments (such as \t(...)) have been stripped.
_DRAWING_STATE_RE = re.compile(r'\\(?:([pP])\s*([+-]?\d+(?:\.\d+)?)\s*(?=\\|$)|([rR]))')
_PAREN_GROUP_RE = re.compile(r'\([^()]*\)')


def _apply_drawing_block(body: str, drawing: bool, had_drawing: bool) -> tuple[bool, bool]:
    """Update ASS drawing-mode state from top-level ``\\p`` and ``\\r`` tags."""
    if '(' in body:
        # Remove balanced parenthesized arguments (e.g. \pos(...), \t(...)) so
        # tags nested inside \t(...) are never treated as top-level tags.
        stripped = _PAREN_GROUP_RE.sub('', body)
        while '(' in stripped:
            next_stripped = _PAREN_GROUP_RE.sub('', stripped)
            if next_stripped == stripped:
                # Malformed/unbalanced parens: fall back to the full parser.
                for tag in parse_override_block(body):
                    if tag.name == 'p' and tag.args:
                        try:
                            drawing = float(tag.args[0]) > 0
                            if drawing:
                                had_drawing = True
                        except ValueError:
                            pass
                    elif tag.name == 'r':
                        drawing = False
                return drawing, had_drawing
            stripped = next_stripped
        body = stripped

    for match in _DRAWING_STATE_RE.finditer(body):
        if match.group(3):
            drawing = False
        else:
            drawing = float(match.group(2)) > 0
            if drawing:
                had_drawing = True
    return drawing, had_drawing


def _clean_display_text(text: str) -> tuple[str, bool]:
    """Return ``(clean_text, has_drawing)`` for row display and list search.

    Strips complete ``{...}`` override blocks (leaving unbalanced braces intact,
    matching ``strip_override_blocks``) and excludes ASS ``\\p[1-9]`` vector
    drawing coordinate runs until ``\\p0`` or ``\\r`` resets drawing mode.
    Plain entries without ``{`` skip all tag scanning.
    """
    first = text.find('{')
    if first == -1:
        return text, False
    close = text.find('}', first + 1)
    if close == -1:
        return text, False

    # Fast path for the common case: a single complete {...} override block.
    if text.find('{', first + 1) == -1:
        body = text[first + 1:close]
        if ('\\p' in body or '\\P' in body) and _DRAWING_HINT_RE.search(body) is not None:
            drawing, had_drawing = _apply_drawing_block(body, False, False)
            if drawing:
                return (text[:first] if first else ''), had_drawing
            rest = text[close + 1:] if first == 0 else text[:first] + text[close + 1:]
            return rest, had_drawing
        return (text[close + 1:] if first == 0 else text[:first] + text[close + 1:]), False

    # Multi-block or nested-brace path: walk blocks with str.find() so huge
    # drawing coordinate runs between blocks are skipped at C speed.
    chunks = []
    drawing = False
    had_drawing = False
    offset = 0
    pos = first
    while pos != -1:
        end = text.find('}', pos + 1)
        if end == -1:
            break
        # Match BLOCK_PATTERN's \{([^{}]*)\} semantics when braces are nested.
        inner = text.find('{', pos + 1, end)
        while inner != -1:
            pos = inner
            inner = text.find('{', pos + 1, end)
        if not drawing and pos > offset:
            chunks.append(text[offset:pos])
        body = text[pos + 1:end]
        if ('\\p' in body or '\\P' in body
                or (drawing and ('\\r' in body or '\\R' in body))):
            drawing, had_drawing = _apply_drawing_block(body, drawing, had_drawing)
        offset = end + 1
        pos = text.find('{', offset)

    if not drawing and offset < len(text):
        chunks.append(text[offset:])
    if not chunks:
        return '', had_drawing
    if len(chunks) == 1:
        return chunks[0], had_drawing
    return ''.join(chunks), had_drawing


def _casefold_with_map(text: str) -> tuple[str, list[int]]:
    """Return ``(text.casefold(), orig_index_per_folded_char)``."""
    folded_chars = []
    index_map = []
    for orig_idx, ch in enumerate(text):
        cf = ch.casefold()
        for fc in cf:
            folded_chars.append(fc)
            index_map.append(orig_idx)
    return "".join(folded_chars), index_map


def _snippet_around_match(clean: str, term: str, limit: int) -> str:
    """Return a display snippet of length <= ``limit`` centered on the first match.

    When ``term`` is empty or matches within the first ``limit`` characters,
    returns ``clean[:limit]`` unchanged.
    """
    if len(clean) <= limit:
        return clean
    if not term:
        return clean[:limit]

    folded = clean.casefold()
    needle = term.casefold()
    if not needle:
        return clean[:limit]
    if len(folded) == len(clean):
        pos = folded.find(needle)
        if pos < 0:
            return clean[:limit]
        match_start, match_end = pos, pos + len(needle)
    else:
        folded, idx_map = _casefold_with_map(clean)
        pos = folded.find(needle)
        if pos < 0:
            return clean[:limit]
        match_start = idx_map[pos]
        match_end = idx_map[pos + len(needle) - 1] + 1

    if match_end <= limit:
        return clean[:limit]

    match_len = match_end - match_start
    inner_limit = max(1, limit - 2)
    if match_len >= inner_limit:
        win_start = match_start
        win_end = min(len(clean), win_start + limit - 1)
        prefix = "…" if win_start > 0 else ""
        suffix = "…" if win_end < len(clean) else ""
        max_body = limit - len(prefix) - len(suffix)
        return f"{prefix}{clean[win_start:win_start + max_body]}{suffix}"

    win_start = max(0, match_start - (inner_limit - match_len) // 2)
    prefix = "…" if win_start > 0 else ""
    body_budget = limit - len(prefix)
    win_end = win_start + body_budget
    if win_end < len(clean):
        body_budget = limit - len(prefix) - 1
        win_end = win_start + body_budget
        suffix = "…"
    else:
        win_end = len(clean)
        suffix = ""
        if win_start > 0:
            win_start = max(0, win_end - (limit - 1))
            prefix = "…" if win_start > 0 else ""
    return f"{prefix}{clean[win_start:win_end]}{suffix}"


def highlight_markup(text: str, term: str) -> str:
    """Return ``text`` escaped for Pango markup, with case-insensitive
    matches of ``term`` wrapped in <b> tags (search-result highlighting)."""
    if not term:
        return GLib.markup_escape_text(text)

    folded = text.casefold()
    needle = term.casefold()
    if not needle:
        return GLib.markup_escape_text(text)

    if len(folded) == len(text):
        parts = []
        idx = 0
        tlen = len(needle)
        while True:
            found = folded.find(needle, idx)
            if found < 0:
                parts.append(GLib.markup_escape_text(text[idx:]))
                break
            parts.append(GLib.markup_escape_text(text[idx:found]))
            parts.append("<b>%s</b>" % GLib.markup_escape_text(text[found:found + tlen]))
            idx = found + tlen
        return "".join(parts)

    folded, idx_map = _casefold_with_map(text)
    parts = []
    f_idx = 0
    orig_cursor = 0
    nlen = len(needle)
    while True:
        found = folded.find(needle, f_idx)
        if found < 0:
            parts.append(GLib.markup_escape_text(text[orig_cursor:]))
            break
        orig_start = idx_map[found]
        orig_end = idx_map[found + nlen - 1] + 1
        if orig_start < orig_cursor:
            f_idx = found + 1
            continue
        parts.append(GLib.markup_escape_text(text[orig_cursor:orig_start]))
        parts.append("<b>%s</b>" % GLib.markup_escape_text(text[orig_start:orig_end]))
        orig_cursor = orig_end
        f_idx = found + nlen
    return "".join(parts)


class SubtitleListItem(GObject.Object):
    """Wrapper object for list store items holding subtitle entry data.

    Fields are stored as plain Python attributes (avoiding per-property
    GObject notify overhead during bulk loads) and formatted/cleaned lazily on
    first access. Bound rows re-render through the single ``changed`` signal,
    which is only emitted while ``_bound_count > 0``.
    """

    __gtype_name__ = 'SubtitleListItem'

    __gsignals__ = {
        'changed': (GObject.SignalFlags.RUN_FIRST, None, ()),
    }

    # Class-level defaults keep per-instance __dict__ compact for unbound items.
    _active_playing = False
    _bound_count = 0
    _search_term = ''
    _format = None
    _entry_layer = 0
    _entry_actor = ''
    _entry_effect = ''
    _entry_is_comment = False
    _clean_text_cache = None
    _has_drawing = False
    _entry_text_cache = None
    _entry_start_cache = None
    _entry_end_cache = None
    _lower_text = None

    def __init__(self, position=0, entry=None, search_term='', fmt=None):
        super().__init__()
        self._position = position
        if search_term:
            self._search_term = search_term
        if fmt is not None:
            self._format = fmt
        # Raw references used by the rebuild diff to detect unchanged items.
        if entry is not None:
            self._entry = entry
            self._text = entry.text
            self._start = entry.start_time
            self._end = entry.end_time
            self._entry_index = entry.index
            self._entry_style = entry.style or ''
            self._entry_layer = getattr(entry, 'layer', 0) or 0
            self._entry_actor = getattr(entry, 'actor', '') or ''
            self._entry_effect = getattr(entry, 'effect', '') or ''
            self._entry_is_comment = bool(getattr(entry, 'is_comment', False))
        else:
            self._entry = None
            self._text = None
            self._start = None
            self._end = None
            self._entry_index = 0
            self._entry_style = ''

    def _ensure_clean_text(self) -> str:
        """Lazily clean raw text (stripping override blocks, HTML tags & ASS drawings)."""
        clean = self._clean_text_cache
        if clean is None:
            raw = self._text
            if raw:
                if self._format in (SubtitleFormat.SRT, SubtitleFormat.VTT):
                    clean = _visible_text(raw, self._format)
                    has_drawing = False
                else:
                    clean, has_drawing = _clean_display_text(raw)
                    if self._format in (SubtitleFormat.ASS, SubtitleFormat.SSA) and '\\' in clean:
                        clean = (
                            clean.replace(r'\N', '\n')
                            .replace(r'\n', '\n')
                            .replace(r'\h', '\u00a0')
                        )
            else:
                clean, has_drawing = '', False
            self._clean_text_cache = clean
            if has_drawing:
                self._has_drawing = True
        return clean

    @property
    def _clean_text(self) -> str:
        return self._ensure_clean_text()

    @_clean_text.setter
    def _clean_text(self, value: str):
        self._clean_text_cache = value
        self._entry_text_cache = None
        self._lower_text = None

    @property
    def position(self) -> int:
        return self._position

    @position.setter
    def position(self, value: int):
        if self._position != value:
            self._position = value
            if self._bound_count > 0:
                self.emit('changed')

    @property
    def entry_index(self) -> int:
        return self._entry_index

    @entry_index.setter
    def entry_index(self, value: int):
        if self._entry_index != value:
            self._entry_index = value
            if self._bound_count > 0:
                self.emit('changed')

    @property
    def entry_text(self) -> str:
        val = self._entry_text_cache
        if val is None:
            clean = self._ensure_clean_text()
            if not clean.strip() and self._has_drawing:
                val = DRAWING_PLACEHOLDER
            elif len(clean) > DISPLAY_TEXT_LIMIT:
                val = _snippet_around_match(clean, self._search_term, DISPLAY_TEXT_LIMIT)
            else:
                val = clean
            self._entry_text_cache = val
        return val

    @entry_text.setter
    def entry_text(self, value: str):
        if self._entry_text_cache != value:
            self._entry_text_cache = value
            if self._bound_count > 0:
                self.emit('changed')

    @property
    def entry_start(self) -> str:
        val = self._entry_start_cache
        if val is None:
            val = str(self._start) if self._start is not None else ''
            self._entry_start_cache = val
        return val

    @entry_start.setter
    def entry_start(self, value: str):
        if self._entry_start_cache != value:
            self._entry_start_cache = value
            if self._bound_count > 0:
                self.emit('changed')

    @property
    def entry_end(self) -> str:
        val = self._entry_end_cache
        if val is None:
            val = str(self._end) if self._end is not None else ''
            self._entry_end_cache = val
        return val

    @entry_end.setter
    def entry_end(self, value: str):
        if self._entry_end_cache != value:
            self._entry_end_cache = value
            if self._bound_count > 0:
                self.emit('changed')

    @property
    def entry_style(self) -> str:
        return self._entry_style

    @entry_style.setter
    def entry_style(self, value: str):
        if self._entry_style != value:
            self._entry_style = value
            if self._bound_count > 0:
                self.emit('changed')

    @property
    def entry_layer(self) -> int:
        return self._entry_layer

    @entry_layer.setter
    def entry_layer(self, value: int):
        value = int(value)
        if self._entry_layer != value:
            self._entry_layer = value
            if self._bound_count > 0:
                self.emit('changed')

    @property
    def entry_actor(self) -> str:
        return self._entry_actor

    @entry_actor.setter
    def entry_actor(self, value: str):
        value = value or ''
        if self._entry_actor != value:
            self._entry_actor = value
            if self._bound_count > 0:
                self.emit('changed')

    @property
    def entry_effect(self) -> str:
        return self._entry_effect

    @entry_effect.setter
    def entry_effect(self, value: str):
        value = value or ''
        if self._entry_effect != value:
            self._entry_effect = value
            if self._bound_count > 0:
                self.emit('changed')

    @property
    def entry_is_comment(self) -> bool:
        return self._entry_is_comment

    @entry_is_comment.setter
    def entry_is_comment(self, value: bool):
        value = bool(value)
        if self._entry_is_comment != value:
            self._entry_is_comment = value
            if self._bound_count > 0:
                self.emit('changed')

    @property
    def search_term(self) -> str:
        return self._search_term

    @search_term.setter
    def search_term(self, value: str):
        if self._search_term != value:
            self._search_term = value
            self._entry_text_cache = None
            if self._bound_count > 0:
                self.emit('changed')

    @property
    def active_playing(self) -> bool:
        return self._active_playing

    @active_playing.setter
    def active_playing(self, value: bool):
        value = bool(value)
        if self._active_playing != value:
            self._active_playing = value
            if self._bound_count > 0:
                self.emit('changed')

    def update_from(self, entry, position=None, fmt=None):
        """Refresh all displayed fields from the document entry."""
        if position is not None:
            self._position = position
        if fmt is not None:
            self._format = fmt
        self._entry = entry
        self._text = entry.text
        self._start = entry.start_time
        self._end = entry.end_time
        self._entry_index = entry.index
        self._entry_style = entry.style or ''
        self._entry_layer = getattr(entry, 'layer', 0) or 0
        self._entry_actor = getattr(entry, 'actor', '') or ''
        self._entry_effect = getattr(entry, 'effect', '') or ''
        self._entry_is_comment = bool(getattr(entry, 'is_comment', False))
        # Invalidate lazy display/timing/search caches.
        self._clean_text_cache = None
        self._has_drawing = False
        self._entry_text_cache = None
        self._entry_start_cache = None
        self._entry_end_cache = None
        self._lower_text = None
        if self._bound_count > 0:
            self.emit('changed')

    def matches_entry(self, entry, fmt=None) -> bool:
        """Whether this item already displays ``entry``.

        Commands replace (rather than mutate) the ``str``/``TimeCode`` objects
        they change, so comparing displayed-field identity is a cheap and
        reliable staleness check for the rebuild diff.
        """
        if fmt is not None and self._format != fmt:
            return False
        return (self._entry is entry
                and self._text is entry.text
                and self._start is entry.start_time
                and self._end is entry.end_time
                and self._entry_style == (entry.style or '')
                and self._entry_layer == (getattr(entry, 'layer', 0) or 0)
                and self._entry_actor == (getattr(entry, 'actor', '') or '')
                and self._entry_effect == (getattr(entry, 'effect', '') or '')
                and self._entry_is_comment == bool(getattr(entry, 'is_comment', False)))


@Gtk.Template(resource_path=template_resource_path('subtitle-list-row'))
class SubtitleListRow(Gtk.Box):
    """A single row in the subtitle list, created by the list factory."""

    __gtype_name__ = 'GsubSubtitleListRow'

    index_label = Gtk.Template.Child()
    text_label = Gtk.Template.Child()
    timing_label = Gtk.Template.Child()


@Gtk.Template(resource_path=template_resource_path('subtitle-list'))
class SubtitleListView(Gtk.Box):
    """Widget displaying a list of subtitle entries with virtualized rendering."""

    __gtype_name__ = 'GsubSubtitleListView'

    __gsignals__ = {
        'entry-selected': (GObject.SignalFlags.RUN_FIRST, None, (int,)),
        'entry-activated': (GObject.SignalFlags.RUN_FIRST, None, (int,)),
        'selection-changed': (GObject.SignalFlags.RUN_FIRST, None, ())
    }

    search_bar = Gtk.Template.Child()
    search_entry = Gtk.Template.Child()
    search_prev_button = Gtk.Template.Child()
    search_next_button = Gtk.Template.Child()
    match_label = Gtk.Template.Child()
    empty_revealer = Gtk.Template.Child()
    list_scroll = Gtk.Template.Child()
    list_view = Gtk.Template.Child()

    def __init__(self):
        super().__init__()

        self.document: SubtitleDocument = None
        self._selected_positions = []
        # Position and item highlighted as "currently playing" (-1 / None = none).
        self._active_position = -1
        self._active_item: SubtitleListItem | None = None

        # Debounce for single-entry refreshes driven by editor-panel edits.
        self._refresh_timeout_id = None
        self._pending_refresh_positions = set()
        self._refresh_debounce_delay = 50  # 50ms debounce

        # Search state.
        self._search_term = ''
        self._search_matches = []
        self._current_match = -1
        # Positions whose items currently carry the search term (only rows
        # that match need it for highlighting; updating just these keeps each
        # keystroke cheap on long documents).
        self._highlighted_positions = set()

        # Create GListStore to hold subtitle entries, paired with a parallel
        # Python list kept strictly in sync so scans, diffs, and renumbering
        # stay in pure Python without crossing the GI boundary per item.
        self.list_store = Gio.ListStore.new(SubtitleListItem)
        self._items: list[SubtitleListItem] = []

        # Create selection model supporting multiple selection
        self.selection_model = Gtk.MultiSelection.new(self.list_store)
        self._selection_changed_id = self.selection_model.connect(
            'selection-changed', self._on_selection_changed)

        # Create factory for list items
        self.factory = Gtk.SignalListItemFactory()
        self.factory.connect('setup', self._on_factory_setup)
        self.factory.connect('bind', self._on_factory_bind)
        self.factory.connect('unbind', self._on_factory_unbind)

        self.list_view.set_model(self.selection_model)
        self.list_view.set_factory(self.factory)
        self.list_view.set_tab_behavior(Gtk.ListTabBehavior.ITEM)
        self.list_view.set_single_click_activate(False)
        self.list_view.connect('activate', self._on_row_activated)

        # Context menu: one persistent popover reused for every right-click.
        # Let GTK position it (it flips near window edges), so the menu never
        # gets squeezed into a scrolling region.
        self.context_menu = Gio.Menu()
        self._rebuild_context_menu()
        self.context_popover = Gtk.PopoverMenu.new_from_model(self.context_menu)
        self.context_popover.set_has_arrow(False)
        self.context_popover.set_parent(self.list_view)

        # Add right-click gesture
        right_click = Gtk.GestureClick.new()
        right_click.set_button(3)
        right_click.connect('pressed', self._on_right_click)
        self.list_view.add_controller(right_click)

        # Add keyboard access to the cue context menu.
        key_controller = Gtk.EventControllerKey.new()
        key_controller.connect('key-pressed', self._on_key_pressed)
        self.list_view.add_controller(key_controller)

        # Search bar wiring. Key capture is scoped to this widget so typing in
        # the editor panel is never hijacked while search is open.
        self.search_bar.set_key_capture_widget(self)
        self.search_bar.connect('notify::search-mode-enabled', self._on_search_mode_changed)
        self.search_entry.connect('changed', self._on_search_changed)
        self.search_entry.connect('next-match', lambda *a: self._search_move(1))
        self.search_entry.connect('previous-match', lambda *a: self._search_move(-1))
        self.search_entry.connect('stop-search', lambda *a: self.set_search_visible(False))
        self.search_prev_button.connect('clicked', lambda *a: self._search_move(-1))
        self.search_next_button.connect('clicked', lambda *a: self._search_move(1))

        search_keys = Gtk.EventControllerKey.new()
        search_keys.connect('key-pressed', self._on_search_key_pressed)
        self.search_entry.add_controller(search_keys)

        self._update_match_label()
        self._update_empty_state()

    # --- Document handling -------------------------------------------------

    def set_document(self, document: SubtitleDocument):
        """Set the subtitle document to display."""
        self.document = document
        self._rebuild_context_menu()
        self.set_search_visible(False)
        self.refresh()

    def _rebuild_context_menu(self):
        """Rebuild right-click context menu based on current document."""
        self.context_menu.remove_all()

        insert_section = Gio.Menu()
        insert_section.append("Insert Above", "win.insert-above")
        insert_section.append("Insert Below", "win.insert-below")
        self.context_menu.append_section(None, insert_section)

        edit_section = Gio.Menu()
        edit_section.append("Duplicate", "win.duplicate-entry")
        remove_item = Gio.MenuItem.new("Remove", "win.remove-entry")
        remove_item.set_attribute_value("accel", GLib.Variant.new_string("Delete"))
        edit_section.append_item(remove_item)
        edit_section.append("Split at Cursor", "win.split-entry")
        edit_section.append("Merge Selected Subtitles", "win.merge-entries")
        edit_section.append("Rebalance Text", "win.rebalance-text")
        self.context_menu.append_section(None, edit_section)

        move_section = Gio.Menu()
        move_section.append("Move Up", "win.move-up")
        move_section.append("Move Down", "win.move-down")
        self.context_menu.append_section(None, move_section)

        translate_section = Gio.Menu()
        translate_section.append(_("Translate Selected…"), "win.translate-selected")
        self.context_menu.append_section(None, translate_section)

        # Only show ASS-only items when applicable
        try:
            fmt = self.document.format if self.document else None
        except Exception:
            fmt = None

        if fmt is not None and getattr(fmt, 'value', None) in ('ass', 'ssa'):
            style_section = Gio.Menu()
            style_section.append("Bulk Apply Style…", "win.bulk-apply-style")
            self.context_menu.append_section(None, style_section)

    # --- Store updates -----------------------------------------------------
    #
    # Structural operations notify the view incrementally: the document has
    # already been mutated by a command, and these methods splice the store to
    # match, renumbering only the shifted items (rows are updated through
    # property notifications, so cost is bounded by the visible rows).

    def entries_inserted(self, position: int, count: int = 1):
        """Notify the view that ``count`` entries were inserted at ``position``."""
        if not self.document or count <= 0:
            return
        entries = self.document.entries
        n = len(entries)
        position = max(0, min(position, n - count))
        term = self._search_term
        fmt = getattr(self.document, 'format', None)
        items = [
            SubtitleListItem(position=position + i,
                             entry=entries[position + i],
                             search_term=term,
                             fmt=fmt)
            for i in range(count)
        ]
        self._items[position:position] = items
        self.list_store.splice(position, 0, items)
        self._renumber_from(position + count)
        self._after_structure_change()

    def entries_removed(self, positions):
        """Notify the view that entries at ``positions`` were removed."""
        if not self.document:
            return
        first = None
        for pos in sorted(set(positions), reverse=True):
            if 0 <= pos < len(self._items):
                del self._items[pos]
                self.list_store.splice(pos, 1, [])
                first = pos
        if first is not None:
            self._renumber_from(first)
            self._after_structure_change()
            # The selection model drops selections for removed items during
            # the splice; resync the cached positions so callers never act on
            # an index that is no longer highlighted.
            self._sync_selection_from_model()

    def entry_moved(self, from_position: int, to_position: int):
        """Notify the view that an entry moved positions in the document."""
        n = len(self._items)
        if (not (0 <= from_position < n) or not (0 <= to_position < n)
                or from_position == to_position):
            return
        item = self._items.pop(from_position)
        self._items.insert(to_position, item)
        self.list_store.splice(from_position, 1, [])
        self.list_store.splice(to_position, 0, [item])
        self._renumber_from(min(from_position, to_position))
        self._after_structure_change()

    def _renumber_from(self, start: int):
        """Update position/index properties of items at or after ``start``."""
        if not self.document:
            return
        entries = self.document.entries
        items = self._items
        for i in range(max(0, start), len(items)):
            item = items[i]
            index = entries[i].index
            if item._position != i or item._entry_index != index:
                item._position = i
                item._entry_index = index
                if item._bound_count > 0:
                    item.emit('changed')

    def _after_structure_change(self):
        self._update_empty_state()
        self._sync_search_after_change()

    def _rebuild_store(self):
        """Rebuild the list store, splicing only the changed range.

        The store and the document usually agree on a large common prefix and
        suffix (undoing an insert touches one row; editing one entry touches
        one row). Unchanged items are detected by identity and kept, so a
        full refresh stays cheap even for very long documents.
        """
        items = self._items
        n_old = len(items)
        if not self.document:
            if n_old:
                items.clear()
                self.list_store.splice(0, n_old, [])
            return

        entries = self.document.entries
        n_new = len(entries)
        term = self._search_term
        fmt = getattr(self.document, 'format', None)

        # Fast path: populating an empty store (e.g. initial set_document).
        if n_old == 0:
            if n_new == 0:
                return
            new_items = [
                SubtitleListItem(position=i, entry=entry, search_term=term, fmt=fmt)
                for i, entry in enumerate(entries)
            ]
            self._items = new_items
            self.list_store.splice(0, 0, new_items)
            return

        # Longest identical prefix.
        p = 0
        limit = n_old if n_old < n_new else n_new
        while p < limit and items[p].matches_entry(entries[p], fmt=fmt):
            p += 1

        # Longest identical suffix (not overlapping the prefix).
        s = 0
        rem_old = n_old - p
        rem_new = n_new - p
        max_s = rem_old if rem_old < rem_new else rem_new
        while s < max_s and items[n_old - 1 - s].matches_entry(entries[n_new - 1 - s], fmt=fmt):
            s += 1

        removed_count = n_old - s - p
        added_count = n_new - s - p
        if removed_count == 0 and added_count == 0:
            return

        new_items = [
            SubtitleListItem(position=i, entry=entries[i], search_term=term, fmt=fmt)
            for i in range(p, n_new - s)
        ]
        if p == 0 and s == 0:
            self._items = new_items
        else:
            items[p:n_old - s] = new_items
        self.list_store.splice(p, removed_count, new_items)
        if removed_count != added_count:
            self._renumber_from(n_new - s)

    def refresh(self, preserve_selection=False):
        """Refresh the entire list by rebuilding the model in one splice."""
        if self._refresh_timeout_id is not None:
            GLib.source_remove(self._refresh_timeout_id)
            self._refresh_timeout_id = None
        self._pending_refresh_positions.clear()
        # Rebuilt items start unhighlighted; forget the stale position and
        # clear any highlight kept alive by an unchanged (identity-preserved)
        # item in O(1) so the view does not show a stale "playing" row.
        self._active_position = -1
        if self._active_item is not None:
            self._active_item.active_playing = False
            self._active_item = None

        old_selection = self._selected_positions.copy() if preserve_selection else []

        # Rebuild and restore selection while selection notifications are
        # blocked, then emit once. This avoids clearing and re-filling the
        # editor panel for every intermediate model change.
        self.selection_model.handler_block(self._selection_changed_id)
        try:
            self._rebuild_store()
            self._selected_positions = []
            if preserve_selection and old_selection:
                n = len(self._items)
                self._selected_positions = [p for p in old_selection if 0 <= p < n]
                for pos in self._selected_positions:
                    self.selection_model.select_item(pos, False)
        finally:
            self.selection_model.handler_unblock(self._selection_changed_id)

        self._after_structure_change()
        self._emit_selection_signals()

    def refresh_entry(self, position: int):
        """Refresh a single entry in the list with debouncing."""
        if not self.document or not (0 <= position < len(self.document.entries)):
            return

        self._pending_refresh_positions.add(position)

        if self._refresh_timeout_id is not None:
            GLib.source_remove(self._refresh_timeout_id)

        self._refresh_timeout_id = GLib.timeout_add(
            self._refresh_debounce_delay, self._process_pending_refreshes
        )

    def _process_pending_refreshes(self):
        """Process all pending entry refreshes in batch."""
        if self.document:
            items = self._items
            entries = self.document.entries
            n = min(len(items), len(entries))
            fmt = getattr(self.document, 'format', None)
            for position in self._pending_refresh_positions:
                if 0 <= position < n:
                    items[position].update_from(entries[position], position, fmt=fmt)

        self._pending_refresh_positions.clear()
        self._refresh_timeout_id = None
        # An edited row may now match (or stop matching) the search term.
        if self._search_term:
            self._recompute_search(jump=False, update_items=True)
        return False  # Don't repeat timeout

    # --- Selection ----------------------------------------------------------

    def _emit_selection_signals(self):
        """Emit selection signals once, reflecting the current state."""
        if self._selected_positions:
            self.emit('entry-selected', self._selected_positions[0])
        else:
            self.emit('entry-selected', -1)
        self.emit('selection-changed')

    def _scroll_to(self, position: int):
        """Scroll the list view to make the given position visible."""
        if 0 <= position < len(self._items):
            self.list_view.scroll_to(position, Gtk.ListScrollFlags.NONE, None)

    def select_entry(self, position: int, clear_others=True):
        """Select an entry by position."""
        if position < 0:
            self.selection_model.unselect_all()
            self._selected_positions = []
            return

        if position < len(self._items):
            if clear_others:
                self._selected_positions = [position]
            elif position not in self._selected_positions:
                self._selected_positions.append(position)
            self.selection_model.select_item(position, bool(clear_others))
        elif clear_others:
            self.selection_model.unselect_all()
            self._selected_positions = []

        self._scroll_to(position)

    def get_selected_positions(self) -> list:
        """Get all currently selected positions."""
        return self._selected_positions.copy()

    def get_selected_position(self) -> int:
        """Get the first selected position (for backward compatibility)."""
        return self._selected_positions[0] if self._selected_positions else -1

    def highlight_active(self, position: int):
        """Mark the row playing in the video, without touching selection.

        Scrolls the row into view and toggles the 'active-playing' CSS class
        on it. Repeated calls with the same position are cheap no-ops.
        """
        position = position if position >= 0 else -1
        if (position == self._active_position
                and (self._active_item is None
                     or self._active_item._position == position)):
            return
        if self._active_item is not None:
            self._active_item.active_playing = False
            self._active_item = None
        self._active_position = position

        if 0 <= position < len(self._items):
            item = self._items[position]
            item.active_playing = True
            self._active_item = item
            self._scroll_to(position)

    # --- List factory -------------------------------------------------------

    def _on_factory_setup(self, factory, list_item):
        """Setup phase: Create the widget structure for list items."""
        list_item.set_child(SubtitleListRow())
        list_item.set_focusable(True)

    def _on_factory_bind(self, factory, list_item):
        """Bind phase: Update widget with actual data."""
        item = list_item.get_item()
        if not item:
            return
        row = list_item.get_child()
        prev = getattr(row, '_bound_item_handler', None)
        if prev:
            prev_item, prev_handler_id = prev
            prev_item.disconnect(prev_handler_id)
            prev_item._bound_count = max(0, prev_item._bound_count - 1)
            row._bound_item_handler = None
        self._apply_item(item, row)
        # Field updates arrive via the lightweight 'changed' signal (no splices).
        item._bound_count += 1
        handler_id = item.connect('changed', self._on_item_changed, row)
        row._bound_item_handler = (item, handler_id)

    def _on_factory_unbind(self, factory, list_item):
        """Unbind phase: Disconnect the item change handler."""
        row = list_item.get_child()
        if row is None:
            return
        bound = getattr(row, '_bound_item_handler', None)
        if bound:
            item, handler_id = bound
            item.disconnect(handler_id)
            item._bound_count = max(0, item._bound_count - 1)
            row._bound_item_handler = None

    def _on_item_changed(self, item, row):
        self._apply_item(item, row)

    def _apply_item(self, item, row):
        """Push all displayed fields of ``item`` onto ``row``."""
        row.index_label.set_text(str(item.entry_index))
        row.text_label.set_markup(highlight_markup(item.entry_text, item.search_term))
        timing_text = f"{item.entry_start} → {item.entry_end}"
        if item.entry_is_comment:
            timing_text += " • Comment"
        if item.entry_style:
            timing_text += f" • Style: {item.entry_style}"
        if item.entry_layer:
            timing_text += f" • L{item.entry_layer}"
        if item.entry_actor:
            timing_text += f" • {item.entry_actor}"
        row.timing_label.set_text(timing_text)
        # Playback highlight is presentation-only (never selection).
        if item.active_playing:
            row.add_css_class('active-playing')
        else:
            row.remove_css_class('active-playing')

    def _on_selection_changed(self, selection_model, position, n_items):
        """Handle selection changes in the ListView."""
        self._sync_selection_from_model()

        # Emit signals
        if self._selected_positions:
            self.emit('entry-selected', self._selected_positions[0])
        else:
            self.emit('entry-selected', -1)

        self.emit('selection-changed')

    def _sync_selection_from_model(self):
        """Refresh the cached positions from the selection model's bitset."""
        bitset = self.selection_model.get_selection()
        self._selected_positions = [
            bitset.get_nth(i) for i in range(bitset.get_size())
        ]

    # --- Empty state ---------------------------------------------------------

    def _update_empty_state(self):
        """Show the empty-state page when there is nothing to display.

        The revealer overlays the whole list, so it must only be an input
        target while actually revealed; otherwise it would swallow every
        click and scroll meant for the list beneath it.
        """
        empty = len(self._items) == 0
        self.empty_revealer.set_reveal_child(empty)
        self.empty_revealer.set_can_target(empty)

    # --- Search ---------------------------------------------------------------

    def set_search_visible(self, visible: bool):
        """Reveal/hide the search bar (clearing highlights when hidden)."""
        if self.search_bar.get_search_mode() != visible:
            self.search_bar.set_search_mode(visible)
        if visible:
            self.search_entry.grab_focus()
        elif self.search_entry.get_text():
            # Triggers 'changed' -> clears highlights and matches.
            self.search_entry.set_text('')

    def _on_search_mode_changed(self, search_bar, _pspec):
        """Keep native Close/Escape dismissal in sync with our search state."""
        if not search_bar.get_search_mode():
            self.set_search_visible(False)
            if self.list_view.get_mapped():
                position = self.get_selected_position()
                if position >= 0:
                    # Resume keyboard navigation from the match or selection.
                    self.list_view.scroll_to(position, Gtk.ListScrollFlags.FOCUS, None)
                self.list_view.grab_focus()

    def _on_search_changed(self, entry):
        term = entry.get_text().strip()
        if term == self._search_term:
            return
        self._search_term = term
        self._recompute_search()

    def _recompute_search(self, jump=True, update_items=True):
        """Recompute match positions for the current search term.

        With ``jump`` the first match is selected and scrolled to; otherwise
        the match closest to the current selection is kept.
        """
        term = self._search_term
        items = self._items
        n = len(items)
        if self.document and term:
            # Scan through the parallel Python list (kept in sync with the
            # store by incremental updates) using lazily cached lowercased
            # clean text (override blocks and ASS drawing payloads excluded),
            # so keystrokes stay cheap on long documents and matches reflect
            # what the rows actually show.
            needle = term.casefold()
            matches = []
            append = matches.append
            for i, item in enumerate(items):
                low = item._lower_text
                if low is None:
                    low = item._ensure_clean_text().casefold()
                    item._lower_text = low
                if needle in low:
                    append(i)
            self._search_matches = matches
        else:
            self._search_matches = []

        match_set = set(self._search_matches)
        if update_items:
            # Only matching rows render differently, so only items entering or
            # leaving the match set need the term; bound rows re-render via
            # 'changed', unbound items skip signal emission and pick it up on bind.
            for pos in self._highlighted_positions | match_set:
                if 0 <= pos < n:
                    items[pos].search_term = term if pos in match_set else ''
        self._highlighted_positions = match_set

        if self._search_matches:
            if not jump:
                selected = self.get_selected_position()
                if selected in match_set:
                    self._current_match = self._search_matches.index(selected)
            else:
                self._current_match = 0
            if not (0 <= self._current_match < len(self._search_matches)):
                self._current_match = 0
            if jump:
                self.select_entry(self._search_matches[self._current_match])
        else:
            self._current_match = -1

        self._update_match_label()

    def _sync_search_after_change(self):
        """Re-sync match positions after the document structure changed."""
        if not self._search_term:
            return
        self._recompute_search(jump=False, update_items=False)

    def _search_move(self, delta: int):
        """Move to the next (1) or previous (-1) match, wrapping around."""
        if not self._search_matches:
            return
        self._current_match = (self._current_match + delta) % len(self._search_matches)
        self.select_entry(self._search_matches[self._current_match])
        self._update_match_label()
        self.search_entry.grab_focus()

    def _on_search_key_pressed(self, controller, keyval, keycode, state):
        """Enter/Shift+Enter jump to the next/previous match."""
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter, Gdk.KEY_ISO_Enter):
            self._search_move(-1 if state & Gdk.ModifierType.SHIFT_MASK else 1)
            return True
        return False

    def _update_match_label(self):
        """Update the "n of m" counter and navigation button sensitivity."""
        has_matches = bool(self._search_matches)
        self.search_prev_button.set_sensitive(has_matches)
        self.search_next_button.set_sensitive(has_matches)
        if not self._search_term:
            self.match_label.set_text("")
        elif has_matches:
            self.match_label.set_text(
                f"{self._current_match + 1} of {len(self._search_matches)}")
        else:
            self.match_label.set_text("No results")

    # --- Input ----------------------------------------------------------------

    def _on_row_activated(self, _list_view, position):
        """Focus editing for the cue activated with Enter or a double click."""
        if self._selected_positions != [position]:
            self.selection_model.select_item(position, True)
        self.emit('entry-activated', position)

    def _on_key_pressed(self, _controller, keyval, _keycode, state):
        """Open the focused or selected cue's context menu from the keyboard."""
        mods = state & Gtk.accelerator_get_default_mod_mask()
        if ((keyval == Gdk.KEY_Menu and not mods)
                or (keyval == Gdk.KEY_F10 and mods == Gdk.ModifierType.SHIFT_MASK)):
            focus = self.get_root().get_focus()
            row = self._find_row(focus)
            if row is not None:
                success, bounds = row.compute_bounds(self.list_view)
                if success:
                    return self._show_row_menu(row, bounds.get_x(), bounds.get_y() + bounds.get_height())
            if self._selected_positions:
                self.context_popover.set_pointing_to(None)
                self.context_popover.popup()
                return True
        return False

    def _on_right_click(self, gesture, n_press, x, y):
        row = self._find_row(self.list_view.pick(x, y, Gtk.PickFlags.DEFAULT))
        if row is not None and self._show_row_menu(row, x, y):
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)

    def _find_row(self, widget):
        while widget is not None and widget is not self.list_view:
            if isinstance(widget, SubtitleListRow):
                return widget
            child = widget.get_first_child()
            if isinstance(child, SubtitleListRow):
                return child
            widget = widget.get_parent()
        return None

    def _show_row_menu(self, row, x, y):
        """Target the cue under the pointer or focus, preserving a selected group."""
        bound = getattr(row, '_bound_item_handler', None)
        if bound is None:
            return False
        position = bound[0].position
        if not self.selection_model.is_selected(position):
            self.selection_model.select_item(position, True)
        row.get_parent().grab_focus()
        rect = Gdk.Rectangle()
        rect.x = int(x)
        rect.y = int(y)
        rect.width = 1
        rect.height = 1
        self.context_popover.set_pointing_to(rect)
        self.context_popover.popup()
        return True
