"""
Editor panel widget.

Provides text and timing editing for the selected subtitle entry.
"""

from dataclasses import dataclass
from typing import Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango

from gsub.bidi import RLM, detect_text_direction
from gsub.models import SubtitleEntry, SubtitleFormat, TimeCode
from gsub.parsers.ass_tags import (  # noqa: E402
    BLOCK_PATTERN,
    parse_override_block,
    split_override_blocks,
    strip_override_blocks,
)
from gsub.quality import QualitySettings, text_metrics
from gsub.resources import get_translator, template_resource_path
from gsub.search import _visible_source  # noqa: E402
from gsub.spellcheck import SpellChecker
from gsub.widgets.tag_editor import TagEditorRows  # noqa: E402

_ = get_translator()


_RESET_TAG_MAP = {
    'b': 'b0',
    'i': 'i0',
    'u': 'u0',
    's': 's0',
    'fn': 'fn',
    'fs': 'fs',
    'c': 'c',
    '1c': '1c',
    '2c': '2c',
    '3c': '3c',
    '4c': '4c',
    'alpha': 'alpha',
    '1a': '1a',
    '2a': '2a',
    '3a': '3a',
    '4a': '4a',
    'fsp': 'fsp',
    'bord': 'bord',
    'shad': 'shad',
    'fscx': 'fscx100',
    'fscy': 'fscy100',
    'frz': 'frz0',
    'frx': 'frx0',
    'fry': 'fry0',
    'blur': 'blur0',
}


_LINE_LEVEL_TAGS = frozenset({
    'an',
    'pos',
    'move',
    'fad',
    'fade',
    'org',
    'clip',
    'iclip',
})

_REFERENCE_STATUS_CLASSES = ("translated", "edited", "failed", "skipped")


def _closing_tags_body(body: str) -> str:
    """Derive ASS closing/reset override tags for a wrapped text span."""
    if not body:
        return ''
    pieces = parse_override_block(body)
    closing = []
    seen = set()
    for piece in reversed(pieces):
        name = piece.name
        if not name or name == 'r':
            continue
        if name in ('b', 'i', 'u', 's'):
            if piece.args and piece.args[0] == '0':
                continue
        reset = _RESET_TAG_MAP.get(name)
        if reset and name not in seen:
            seen.add(name)
            closing.append('\\' + reset)
    if not closing and any(
        p.name and p.name != 'r' and p.name not in _LINE_LEVEL_TAGS
        for p in pieces
    ):
        return '\\r'
    return ''.join(closing)


def map_match_to_editor_span(
    entry_text: str,
    fmt: SubtitleFormat,
    field: str,
    start: int,
    end: int,
) -> tuple[int, int] | None:
    """Map a SearchMatch ``(start, end)`` span in ``field`` to EditorPanel buffer offsets.

    Returns ``None`` for non-text metadata fields or when an ASS match falls
    entirely inside stripped ``{...}`` override blocks.
    """
    if field in ("style", "actor", "effect") or field not in ("visible", "raw"):
        return None
    text = entry_text or ""
    if start >= end or end <= 0:
        return None

    if fmt in (SubtitleFormat.ASS, SubtitleFormat.SSA):
        raw_to_clean = [0] * (len(text) + 1)
        clean_pos = 0
        last = 0
        for block in BLOCK_PATTERN.finditer(text):
            for i in range(last, block.start()):
                raw_to_clean[i] = clean_pos
                clean_pos += 1
            for i in range(block.start(), block.end()):
                raw_to_clean[i] = clean_pos
            last = block.end()
        for i in range(last, len(text)):
            raw_to_clean[i] = clean_pos
            clean_pos += 1
        raw_to_clean[len(text)] = clean_pos

        if field == "raw":
            s = max(0, min(int(start), len(text)))
            e = max(s, min(int(end), len(text)))
            cs, ce = raw_to_clean[s], raw_to_clean[e]
            return (cs, ce) if cs < ce else None

        _vis, spans = _visible_source(text, fmt)
        s = max(0, int(start))
        e = min(int(end), len(spans))
        if s >= e:
            return None
        rs = spans[s][0]
        re_ = spans[e - 1][1]
        cs, ce = raw_to_clean[rs], raw_to_clean[re_]
        return (cs, ce) if cs < ce else None

    if fmt in (SubtitleFormat.SRT, SubtitleFormat.VTT):
        if field == "raw":
            n = len(text)
            s = max(0, min(int(start), n))
            e = max(s, min(int(end), n))
            return (s, e) if s < e else None

        _vis, spans = _visible_source(text, fmt)
        s = max(0, int(start))
        e = min(int(end), len(spans))
        if s >= e:
            return None
        rs = spans[s][0]
        re_ = spans[e - 1][1]
        return (rs, re_) if rs < re_ else None

    return None


class _NaturalWidthLayout(Gtk.BinLayout):
    """BinLayout requesting at least a target natural width without raising minimum width."""

    def __init__(self, natural_width: int = 500):
        super().__init__()
        self._natural_width = natural_width

    def do_measure(self, widget, orientation, for_size):
        minimum = 0
        natural = 0
        min_base = -1
        nat_base = -1
        child = widget.get_first_child()
        while child is not None:
            if child.should_layout():
                c_min, c_nat, c_min_b, c_nat_b = child.measure(orientation, for_size)
                minimum = max(minimum, c_min)
                natural = max(natural, c_nat)
                if c_min_b > -1:
                    min_base = max(min_base, c_min_b)
                if c_nat_b > -1:
                    nat_base = max(nat_base, c_nat_b)
            child = child.get_next_sibling()
        if orientation == Gtk.Orientation.HORIZONTAL:
            natural = max(natural, self._natural_width)
            return minimum, natural, -1, -1
        return minimum, natural, min_base, nat_base


@dataclass
class _TagGroup:
    """A non-leading {...} block anchored to its offset in the buffer.

    The offset is shifted by buffer edits (see the insert-text/delete-range
    handlers) so recomposition keeps splicing the block back in at its
    position within the (possibly edited) clean text — line-start and
    mid-line blocks alike. The block is edited through its own nested
    expander row (header), whose title/subtitle track the anchor's line
    while the text is edited (see _refresh_tag_group_headers).
    """
    offset: int
    header: Adw.ExpanderRow
    editor: TagEditorRows
    add_button: Gtk.MenuButton


@Gtk.Template(resource_path=template_resource_path('editor-panel'))
class EditorPanel(Gtk.Box):
    """Widget for editing subtitle text and timing."""

    __gtype_name__ = 'GsubEditorPanel'

    __gsignals__ = {
        "text-changed": (GObject.SignalFlags.RUN_FIRST, None, (int, str)),
        "timing-changed": (GObject.SignalFlags.RUN_FIRST, None, (int, object, object)),
        "style-changed": (GObject.SignalFlags.RUN_FIRST, None, (int, object)),
        "position-changed": (GObject.SignalFlags.RUN_FIRST, None, (int, int, int, int)),
        "entry-metadata-changed": (GObject.SignalFlags.RUN_FIRST, None, (int, int, str, str)),
        "multi-style-changed": (GObject.SignalFlags.RUN_FIRST, None, (object, str)),
        "multi-metadata-changed": (GObject.SignalFlags.RUN_FIRST, None, (object, object, object, object)),
        "multi-position-changed": (GObject.SignalFlags.RUN_FIRST, None, (object, object, object, object)),
        "translate-cue-requested": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "revert-cue-requested": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "close-reference-requested": (GObject.SignalFlags.RUN_FIRST, None, ()),
    }

    # Template children.
    style_row = Gtk.Template.Child()
    text_expander = Gtk.Template.Child()
    reference_card = Gtk.Template.Child()
    reference_title = Gtk.Template.Child()
    reference_status_pill = Gtk.Template.Child()
    ref_copy_btn = Gtk.Template.Child()
    ref_translate_btn = Gtk.Template.Child()
    ref_revert_btn = Gtk.Template.Child()
    ref_close_btn = Gtk.Template.Child()
    reference_scroll = Gtk.Template.Child()
    reference_text_label = Gtk.Template.Child()
    text_toolbar = Gtk.Template.Child()
    text_toolbar_sep = Gtk.Template.Child()
    srt_format_bar = Gtk.Template.Child()
    bidi_label_box = Gtk.Template.Child()
    srt_bold_btn = Gtk.Template.Child()
    srt_italic_btn = Gtk.Template.Child()
    srt_underline_btn = Gtk.Template.Child()
    srt_color_btn = Gtk.Template.Child()
    bidi_controls_bar = Gtk.Template.Child()
    dir_auto_btn = Gtk.Template.Child()
    dir_ltr_btn = Gtk.Template.Child()
    dir_rtl_btn = Gtk.Template.Child()
    insert_rlm_btn = Gtk.Template.Child()
    text_view = Gtk.Template.Child()
    readability_row = Gtk.Template.Child()
    formatting_expander = Gtk.Template.Child()
    add_tag_button = Gtk.Template.Child()
    start_expander = Gtk.Template.Child()
    start_hour = Gtk.Template.Child()
    start_minute = Gtk.Template.Child()
    start_second = Gtk.Template.Child()
    start_milli = Gtk.Template.Child()
    end_expander = Gtk.Template.Child()
    end_hour = Gtk.Template.Child()
    end_minute = Gtk.Template.Child()
    end_second = Gtk.Template.Child()
    end_milli = Gtk.Template.Child()
    duration_row = Gtk.Template.Child()
    timing_group = Gtk.Template.Child()
    position_group = Gtk.Template.Child()
    margin_l_row = Gtk.Template.Child()
    margin_l_spin = Gtk.Template.Child()
    margin_r_row = Gtk.Template.Child()
    margin_r_spin = Gtk.Template.Child()
    margin_v_row = Gtk.Template.Child()
    margin_v_spin = Gtk.Template.Child()
    metadata_group = Gtk.Template.Child()
    layer_spin = Gtk.Template.Child()
    actor_row = Gtk.Template.Child()
    effect_row = Gtk.Template.Child()

    def __init__(self):
        super().__init__()

        self.current_entry: SubtitleEntry = None
        self.current_position = -1
        self._multi_positions: list[int] = []
        self._updating = False  # Flag to prevent signal loops
        self._text_change_timeout_id = None  # For debouncing text changes
        self._pending_text = None

        self._timing_changed_id = None  # For debouncing timing changes
        self._pending_timing_values = None
        self._position_changed_id = None  # For debouncing position changes
        self._pending_position_values = None
        self._dirty_position_fields: set[str] = set()
        self._metadata_changed_id = None  # For debouncing ASS metadata changes
        self._pending_metadata_values = None
        self._dirty_metadata_fields: set[str] = set()
        self._style_has_mixed_sentinel = False
        self._current_selected_style: str | None = None

        self._default_margin_l_subtitle = self.margin_l_row.get_subtitle() or ""
        self._default_margin_r_subtitle = self.margin_r_row.get_subtitle() or ""
        self._default_margin_v_subtitle = self.margin_v_row.get_subtitle() or ""
        self._default_layer_subtitle = self.layer_spin.get_subtitle() or ""
        self._default_actor_title = self.actor_row.get_title() or ""
        self._default_effect_title = self.effect_row.get_title() or ""

        self._quality_settings = QualitySettings()
        self._highlight_quality_live = True

        # Inline spellcheck state (lazy-initialized via set_spellcheck_settings).
        self._spellcheck_enabled = False
        self._spell_checker: Optional[SpellChecker] = None
        self._owns_spell_checker = False
        self._spell_language: Optional[str] = None
        self._spell_config_dir: Optional[str] = None
        self._spellcheck_timeout_id = None
        self._misspelled_spans: list[tuple[int, int, str]] = []
        self._spell_click_span: Optional[tuple[int, int, str]] = None

        # Editor paragraph direction mode ("auto" | "ltr" | "rtl").
        self._text_direction_mode = "auto"

        # Original Reference card state (shown during translation sessions).
        self._reference_raw_text: Optional[str] = None
        self._reference_display_text: str = ""
        self._reference_status_css: Optional[str] = None
        self._reference_busy: bool = False
        self._reference_can_translate: bool = False
        self._reference_can_revert: bool = False

        # Style dropdown model (ASS/SSA only; the row is hidden by default in
        # the template).
        self.style_model = Gtk.StringList.new([])
        self.style_row.set_model(self.style_model)
        self.style_row.connect("notify::selected", self._on_style_selected)

        # Text buffer is created in code and bound to the templated text view.
        # It always holds the clean text (every {...} override block is edited
        # through the Formatting rows, including mid-line ones).
        self.text_buffer = Gtk.TextBuffer()
        self._anchor_tag = self.text_buffer.create_tag(
            "tag-anchor",
            underline=Pango.Underline.LOW,
            background_rgba=Gdk.RGBA(0.35, 0.55, 0.85, 0.22),
        )
        self._match_tag = self.text_buffer.create_tag(
            "search-match",
            background_rgba=Gdk.RGBA(0.95, 0.75, 0.20, 0.45),
        )
        self._spell_error_tag = self.text_buffer.create_tag(
            "spell-error",
            underline=Pango.Underline.ERROR,
        )
        # In GTK4 TextView, Pango auto-dir aligns RTL paragraphs to the right
        # under Justification.LEFT and inverts them under Justification.RIGHT.
        # Applying this tag ONLY to lines whose Pango base direction differs
        # from the target direction keeps Arabic/Hebrew right-aligned without
        # ever inverting them.
        self._dir_flip_tag = self.text_buffer.create_tag(
            "dir-align-flip",
            justification=Gtk.Justification.RIGHT,
        )
        self._anchor_marks: list[Gtk.TextMark] = []
        self.text_buffer.connect("changed", self._on_text_buffer_changed)
        # Shift the tracked block offsets as the user edits the text; they
        # never emit text-changed themselves (the debounced changed path
        # recomposes after edits, as for any buffer change).
        self.text_buffer.connect("insert-text", self._on_buffer_insert_text)
        self.text_buffer.connect("delete-range", self._on_buffer_delete_range)
        self.text_view.set_buffer(self.text_buffer)

        # Right-click context menu: the text view's own menu (Copy, Paste,
        # Select All, …) with our items appended via extra-menu. A custom
        # popover here popped a second grabbing popup alongside the text
        # view's built-in one, and the contention broke dismissal, item
        # activation and sizing; GTK's menu does all three right.
        self._inline_click_offset = None
        inline_actions = Gio.SimpleActionGroup()
        action = Gio.SimpleAction.new('add', None)
        action.connect('activate', self._on_inline_add_tags)
        inline_actions.add_action(action)
        self.text_view.insert_action_group('text-tags', inline_actions)

        spell_actions = Gio.SimpleActionGroup()
        replace_action = Gio.SimpleAction.new('replace', GLib.VariantType.new('s'))
        replace_action.connect('activate', self._on_spell_replace)
        spell_actions.add_action(replace_action)
        add_word_action = Gio.SimpleAction.new('add-word', None)
        add_word_action.connect('activate', self._on_spell_add_word)
        spell_actions.add_action(add_word_action)
        ignore_word_action = Gio.SimpleAction.new('ignore-word', None)
        ignore_word_action.connect('activate', self._on_spell_ignore_word)
        spell_actions.add_action(ignore_word_action)
        no_sugg_action = Gio.SimpleAction.new('no-suggestions', None)
        no_sugg_action.set_enabled(False)
        spell_actions.add_action(no_sugg_action)
        self.text_view.insert_action_group('spell', spell_actions)

        # "Add Formatting Here" is appended for ASS/SSA in
        # set_document_context, once the format is known.
        self._inline_menu = Gio.Menu()
        self.text_view.set_extra_menu(self._inline_menu)

        # The built-in menu pops on right-click in BUBBLE phase; running in
        # CAPTURE phase (without claiming) lets us record the click offset and
        # populate spellcheck suggestions in extra-menu BEFORE GTK pops it.
        text_right_click = Gtk.GestureClick.new()
        text_right_click.set_button(3)
        text_right_click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        text_right_click.connect('pressed', self._on_text_right_click)
        self.text_view.add_controller(text_right_click)
        self.connect("unrealize", EditorPanel._on_unrealize)

        # Row count of the leading block's editor; a grown count means a
        # row was added and the group headers must be moved after it.
        self._leading_row_count = 0

        # Visual editor for the leading override block (ASS/SSA only), plus
        # one _TagGroup per additional block, wherever it sits.
        self.tag_editor = TagEditorRows(self.formatting_expander)
        self.tag_editor.connect("changed", self._on_tag_editor_changed)
        self.tag_editor.connect("row-added", self._on_tag_editor_row_added)
        self.tag_editor.setup_add_button(self.add_tag_button)
        self._tag_groups: list[_TagGroup] = []

        # Configure the time spin buttons (adjustments + scroll-wheel disabling).
        self._setup_spin_button(self.start_hour, 0, 23)
        self._setup_spin_button(self.start_minute, 0, 59)
        self._setup_spin_button(self.start_second, 0, 59)
        self._setup_spin_button(self.start_milli, 0, 999, 1)
        self._setup_spin_button(self.end_hour, 0, 23)
        self._setup_spin_button(self.end_minute, 0, 59)
        self._setup_spin_button(self.end_second, 0, 59)
        self._setup_spin_button(self.end_milli, 0, 999, 1)

        # Connect timing change signals
        for spin in [
            self.start_hour,
            self.start_minute,
            self.start_second,
            self.start_milli,
            self.end_hour,
            self.end_minute,
            self.end_second,
            self.end_milli,
        ]:
            spin.connect("value-changed", self._on_timing_changed)

        # Position margin spin buttons (ASS/SSA only; group is hidden by default).
        self._setup_margin_spin(self.margin_l_spin)
        self._setup_margin_spin(self.margin_r_spin)
        self._setup_margin_spin(self.margin_v_spin)
        self.margin_l_spin.connect("value-changed", self._on_position_changed)
        self.margin_r_spin.connect("value-changed", self._on_position_changed)
        self.margin_v_spin.connect("value-changed", self._on_position_changed)

        # ASS metadata fields (layer, actor, effect).
        self.layer_spin.connect("notify::value", self._on_metadata_changed)
        self.actor_row.connect("notify::text", self._on_metadata_changed)
        self.effect_row.connect("notify::text", self._on_metadata_changed)
        self.actor_row.connect("entry-activated", self._on_metadata_entry_activated)
        self.effect_row.connect("entry-activated", self._on_metadata_entry_activated)

        # Initially disabled
        self.set_sensitive(False)

        # ASS/SSA support
        self._format = None
        self._styles = []

    def _setup_spin_button(
        self, spin: Gtk.SpinButton, min_val: int, max_val: int, step: int = 1
    ) -> None:
        """Apply adjustment, numeric mode, width, and scroll-wheel disabling to a
        templated time spin button."""
        adjustment = Gtk.Adjustment(
            value=0,
            lower=min_val,
            upper=max_val,
            step_increment=step,
            page_increment=step * 10,
            page_size=0,
        )
        spin.set_adjustment(adjustment)
        spin.set_numeric(True)
        spin.set_width_chars(5 if max_val >= 100 else 4)

        # Disable scroll wheel to prevent accidental value changes
        scroll_controller = Gtk.EventControllerScroll.new(
            Gtk.EventControllerScrollFlags.BOTH_AXES
        )
        scroll_controller.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        scroll_controller.connect("scroll", lambda *_: True)
        spin.add_controller(scroll_controller)

    def _setup_margin_spin(self, spin: Gtk.SpinButton) -> None:
        """Configure a position-margin spin button (0-9999)."""
        spin.set_adjustment(Gtk.Adjustment(
            value=0, lower=0, upper=9999, step_increment=1, page_increment=10, page_size=0
        ))
        spin.set_numeric(True)
        spin.set_width_chars(5)

    def set_quality_settings(self, settings: QualitySettings, *, highlight_live: bool = True):
        """Update quality thresholds used to highlight readability_row."""
        self._quality_settings = settings or QualitySettings()
        self._highlight_quality_live = bool(highlight_live)
        self._update_readability()

    def _snap_milli(self, ms: int) -> int:
        if self._format in (SubtitleFormat.ASS, SubtitleFormat.SSA):
            return min(990, max(0, int(round(ms / 10.0)) * 10))
        return min(999, max(0, int(ms)))

    def _reset_mixed_indicators(self):
        """Restore default labels/subtitles and drop any mixed-style sentinel."""
        if self._style_has_mixed_sentinel:
            self._style_has_mixed_sentinel = False
            self.style_model.splice(0, self.style_model.get_n_items(), self._styles)
        self.style_row.set_subtitle("")
        self.margin_l_row.set_subtitle(self._default_margin_l_subtitle)
        self.margin_r_row.set_subtitle(self._default_margin_r_subtitle)
        self.margin_v_row.set_subtitle(self._default_margin_v_subtitle)
        self.layer_spin.set_subtitle(self._default_layer_subtitle)
        self.actor_row.set_title(self._default_actor_title)
        self.effect_row.set_title(self._default_effect_title)

    def set_document_context(self, fmt: SubtitleFormat, style_names: list[str]):
        """Provide document format and styles for style dropdown."""
        self._format = fmt
        self._styles = style_names or ["Default"]

        is_ass = fmt in (SubtitleFormat.ASS, SubtitleFormat.SSA)
        is_srt_vtt = fmt in (SubtitleFormat.SRT, SubtitleFormat.VTT)

        prev_updating = self._updating
        self._updating = True
        try:
            if not is_ass:
                self._style_has_mixed_sentinel = False
            items = (
                [_("Mixed")] + self._styles
                if self._style_has_mixed_sentinel
                else self._styles
            )
            # Update style dropdown without emitting spurious style-changed.
            self.style_model.splice(0, self.style_model.get_n_items(), items)
            self.style_row.set_visible(is_ass)
            self.position_group.set_visible(is_ass)
            self.metadata_group.set_visible(is_ass)
            self.srt_format_bar.set_visible(is_srt_vtt)
            self._sync_text_toolbar_chrome()

            if is_ass and self.current_entry is not None:
                try:
                    idx = self._styles.index(self.current_entry.style or "Default")
                except ValueError:
                    idx = 0
                self.style_row.set_selected(idx)
                self._current_selected_style = self._styles[idx]
            elif is_ass and self._style_has_mixed_sentinel:
                self.style_row.set_selected(0)
                self._current_selected_style = None
            elif not is_ass:
                self._current_selected_style = None

            # 10 ms millisecond step (0..990) for ASS/SSA (centisecond format),
            # 1 ms (0..999) for SRT/VTT.
            step = 10 if is_ass else 1
            page = 100 if is_ass else 10
            upper = 990 if is_ass else 999
            for spin in (self.start_milli, self.end_milli):
                adj = spin.get_adjustment()
                adj.set_upper(upper)
                adj.set_step_increment(step)
                adj.set_page_increment(page)
                spin.set_snap_to_ticks(is_ass)
                if is_ass:
                    snapped = self._snap_milli(spin.get_value_as_int())
                    if spin.get_value_as_int() != snapped:
                        spin.set_value(snapped)

            # Context menu: append Add Formatting Here only where tags exist.
            self._spell_click_span = None
            self._rebuild_inline_menu()
        finally:
            self._updating = prev_updating
        if self.current_entry is not None:
            self._apply_text_direction()
            if self._spellcheck_enabled:
                self.run_spellcheck_now()
        if self._reference_raw_text is not None:
            self._apply_reference_display()
            self._sync_reference_action_sensitivity()

    def set_entry(self, entry: SubtitleEntry, position: int):
        """Set the current entry to edit."""
        self.flush_pending_changes()

        self._multi_positions = []
        self._inline_click_offset = None
        self._spell_click_span = None
        self.current_entry = entry
        self.current_position = position
        self._updating = True
        try:
            self._reset_mixed_indicators()
            self.text_view.set_sensitive(True)
            self.text_expander.set_sensitive(True)
            self.text_expander.set_subtitle(_("Edit the subtitle text"))
            self.bidi_controls_bar.set_visible(True)
            self._sync_text_toolbar_chrome()
            self.timing_group.set_sensitive(True)

            # Update style, margins, and ASS metadata (ASS/SSA)
            is_ass = self._format in (SubtitleFormat.ASS, SubtitleFormat.SSA)
            if is_ass:
                try:
                    idx = self._styles.index(entry.style or "Default")
                except ValueError:
                    idx = 0
                self.style_row.set_selected(idx)
                self._current_selected_style = self._styles[idx]

                # Update position margins
                self.margin_l_spin.set_value(getattr(entry, 'margin_l', 0))
                self.margin_r_spin.set_value(getattr(entry, 'margin_r', 0))
                self.margin_v_spin.set_value(getattr(entry, 'margin_v', 0))

                # Update ASS metadata
                self.layer_spin.set_value(getattr(entry, 'layer', 0))
                self.actor_row.set_text(getattr(entry, 'actor', '') or '')
                self.effect_row.set_text(getattr(entry, 'effect', '') or '')

            # Update text. For ASS/SSA every {...} block is edited through the
            # Formatting rows: the block at offset 0 (if any) through the
            # leading rows, every other block — line-start or mid-line —
            # through its own "Line N tags" group, so the buffer holds clean
            # text only.
            if is_ass:
                self._load_tagged_text(entry.text)
            else:
                self._clear_tag_groups()
                self.text_buffer.set_text(entry.text)
                self.tag_editor.load_body(None)
                self._leading_row_count = 0
                self._refresh_anchor_highlights()
            self.formatting_expander.set_visible(is_ass)
            self.srt_format_bar.set_visible(
                self._format in (SubtitleFormat.SRT, SubtitleFormat.VTT)
            )
            self._sync_text_toolbar_chrome()
            self._update_formatting_subtitle()

            # Update start time
            self.start_hour.set_value(entry.start_time.hours)
            self.start_minute.set_value(entry.start_time.minutes)
            self.start_second.set_value(entry.start_time.seconds)
            self.start_milli.set_value(self._snap_milli(entry.start_time.milliseconds))

            # Update end time
            self.end_hour.set_value(entry.end_time.hours)
            self.end_minute.set_value(entry.end_time.minutes)
            self.end_second.set_value(entry.end_time.seconds)
            self.end_milli.set_value(self._snap_milli(entry.end_time.milliseconds))

            # Update duration
            self._update_duration()
            self._rebuild_inline_menu()
            self._apply_text_direction()
            if self._spellcheck_enabled:
                self.run_spellcheck_now()
            else:
                self._clear_spellcheck_highlights()
        finally:
            self._updating = False
        self.set_sensitive(True)

    def set_multi_entries(self, entries: list[SubtitleEntry], positions: list[int]):
        """Enter multi-cue edit mode: ASS style/metadata/margins remain editable."""
        self.flush_pending_changes()
        if not entries or len(positions) <= 1:
            self.clear()
            return

        self._multi_positions = list(positions)
        self._inline_click_offset = None
        self._spell_click_span = None
        self.current_entry = None
        self.current_position = -1
        self._updating = True
        try:
            self._reset_mixed_indicators()
            self.text_buffer.set_text("")
            self.tag_editor.load_body(None)
            self._leading_row_count = 0
            self._clear_tag_groups()
            self._refresh_anchor_highlights()
            self._clear_spellcheck_highlights()
            self._clear_direction_tags()
            self._rebuild_inline_menu()
            self.clear_reference()

            self.text_view.set_sensitive(False)
            self.text_expander.set_sensitive(False)
            self.text_expander.set_subtitle(_("%d subtitles selected") % len(positions))
            self.formatting_expander.set_visible(False)
            self.srt_format_bar.set_visible(False)
            self.bidi_controls_bar.set_visible(False)
            self._sync_text_toolbar_chrome()
            self.timing_group.set_sensitive(False)
            self.readability_row.remove_css_class("warning")
            self.readability_row.remove_css_class("error")
            self.readability_row.set_subtitle(_("%d subtitles selected") % len(positions))

            is_ass = self._format in (SubtitleFormat.ASS, SubtitleFormat.SSA)
            if is_ass:
                mixed_label = _("Mixed values")

                styles = {e.style or "Default" for e in entries}
                if len(styles) > 1:
                    self._style_has_mixed_sentinel = True
                    self.style_model.splice(
                        0, self.style_model.get_n_items(), [_("Mixed")] + self._styles
                    )
                    self.style_row.set_selected(0)
                    self.style_row.set_subtitle(mixed_label)
                    self._current_selected_style = None
                else:
                    try:
                        idx = self._styles.index(next(iter(styles)))
                    except ValueError:
                        idx = 0
                    self.style_row.set_selected(idx)
                    self._current_selected_style = self._styles[idx]

                for attr, spin, row in (
                    ('margin_l', self.margin_l_spin, self.margin_l_row),
                    ('margin_r', self.margin_r_spin, self.margin_r_row),
                    ('margin_v', self.margin_v_spin, self.margin_v_row),
                ):
                    vals = {getattr(e, attr, 0) for e in entries}
                    if len(vals) > 1:
                        spin.set_value(0)
                        row.set_subtitle(mixed_label)
                    else:
                        spin.set_value(next(iter(vals)))

                layer_vals = {getattr(e, 'layer', 0) for e in entries}
                if len(layer_vals) > 1:
                    self.layer_spin.set_value(0)
                    self.layer_spin.set_subtitle(mixed_label)
                else:
                    self.layer_spin.set_value(next(iter(layer_vals)))

                actor_vals = {getattr(e, 'actor', '') or '' for e in entries}
                if len(actor_vals) > 1:
                    self.actor_row.set_text("")
                    self.actor_row.set_title(_("%s (Mixed)") % self._default_actor_title)
                else:
                    self.actor_row.set_text(next(iter(actor_vals)))

                effect_vals = {getattr(e, 'effect', '') or '' for e in entries}
                if len(effect_vals) > 1:
                    self.effect_row.set_text("")
                    self.effect_row.set_title(_("%s (Mixed)") % self._default_effect_title)
                else:
                    self.effect_row.set_text(next(iter(effect_vals)))
        finally:
            self._updating = False
        self.set_sensitive(self._format in (SubtitleFormat.ASS, SubtitleFormat.SSA))

    def clear(self):
        """Clear the editor."""
        # A cleared editor can belong to a document that was just replaced.
        # Cancel all old sources; callers flush before replacing a document.
        self._cancel_pending_changes()

        self.current_entry = None
        self.current_position = -1
        self._multi_positions = []
        self._inline_click_offset = None
        self._spell_click_span = None
        self._current_selected_style = None
        self._updating = True
        try:
            self._reset_mixed_indicators()
            self.text_view.set_sensitive(True)
            self.text_expander.set_sensitive(True)
            self.text_expander.set_subtitle(_("Edit the subtitle text"))
            self.bidi_controls_bar.set_visible(True)
            self._sync_text_toolbar_chrome()
            self.timing_group.set_sensitive(True)

            self.text_buffer.set_text("")
            self.tag_editor.load_body(None)
            self._leading_row_count = 0
            self._clear_tag_groups()
            self._refresh_anchor_highlights()
            self._clear_spellcheck_highlights()
            self._clear_direction_tags()
            self._rebuild_inline_menu()
            self.clear_match_highlight()
            self.clear_reference()

            for spin in [
                self.start_hour,
                self.start_minute,
                self.start_second,
                self.start_milli,
                self.end_hour,
                self.end_minute,
                self.end_second,
                self.end_milli,
            ]:
                spin.set_value(0)

            self.margin_l_spin.set_value(0)
            self.margin_r_spin.set_value(0)
            self.margin_v_spin.set_value(0)
            self.layer_spin.set_value(0)
            self.actor_row.set_text("")
            self.effect_row.set_text("")
        finally:
            self._updating = False
        self.readability_row.remove_css_class("warning")
        self.readability_row.remove_css_class("error")
        self.readability_row.set_subtitle(_("No subtitle selected"))
        self.set_sensitive(False)

    def _cancel_pending_changes(self):
        for timer_attr in ("_text_change_timeout_id", "_timing_changed_id",
                           "_position_changed_id", "_metadata_changed_id",
                           "_spellcheck_timeout_id"):
            source_id = getattr(self, timer_attr)
            if source_id is not None:
                GLib.source_remove(source_id)
                setattr(self, timer_attr, None)
        self._pending_text = None
        self._pending_timing_values = None
        self._pending_position_values = None
        self._dirty_position_fields.clear()
        self._pending_metadata_values = None
        self._dirty_metadata_fields.clear()

    def flush_pending_changes(self):
        """Commit debounced edits before a command, save, or entry switch.

        Capture the original position and cancel sources before emitting: a
        signal handler may change selection or refresh this editor.
        """
        position = self.current_position
        multi_positions = list(self._multi_positions)
        text = self._pending_text
        timing = self._pending_timing_values
        margins = self._pending_position_values
        metadata = self._pending_metadata_values
        self._cancel_pending_changes()
        if multi_positions:
            if margins is not None:
                self.emit("multi-position-changed", multi_positions, *margins)
            if metadata is not None:
                self.emit("multi-metadata-changed", multi_positions, *metadata)
            return
        if position < 0:
            return
        if text is not None:
            self.emit("text-changed", position, text)
        if timing is not None:
            self.emit("timing-changed", position, *timing)
        if margins is not None:
            self.emit("position-changed", position, *margins)
        if metadata is not None:
            self.emit("entry-metadata-changed", position, *metadata)

    def get_split_offset(self) -> int:
        """Text cursor offset (clean text for ASS/SSA, source text for SRT)."""
        return self.text_buffer.get_iter_at_mark(self.text_buffer.get_insert()).get_offset()

    def focus_text(self):
        """Focus the text editor."""
        self.text_view.grab_focus()

    # --- Original Reference card (translation sessions) ------------------------

    def _format_reference_display_text(self, raw_text: str) -> str:
        """Compute clean read-only display text matching EditorPanel conventions."""
        if not raw_text:
            return ""
        if self._format in (SubtitleFormat.ASS, SubtitleFormat.SSA):
            clean = strip_override_blocks(raw_text)
            return (
                clean.replace(r"\N", "\n")
                .replace(r"\n", "\n")
                .replace(r"\h", "\u00a0")
            )
        return raw_text

    def _reference_copy_text(self) -> str:
        """Return clean display text when non-blank, else raw original fallback."""
        if self._reference_display_text and self._reference_display_text.strip():
            return self._reference_display_text
        return self._reference_raw_text or ""

    def _apply_reference_display(self) -> None:
        """Populate reference_text_label text, dim placeholder, and BiDi direction."""
        if self._reference_raw_text is None:
            return
        display = self._format_reference_display_text(self._reference_raw_text)
        self._reference_display_text = display
        if display.strip():
            self.reference_text_label.set_text(display)
            self.reference_text_label.remove_css_class("dim-label")
            fmt = self._format or SubtitleFormat.SRT
            direction = detect_text_direction(self._reference_raw_text, fmt)
            if direction == "rtl":
                self.reference_text_label.set_direction(Gtk.TextDirection.RTL)
            elif direction == "ltr":
                self.reference_text_label.set_direction(Gtk.TextDirection.LTR)
            else:
                self.reference_text_label.set_direction(Gtk.TextDirection.NONE)
        else:
            self.reference_text_label.set_text(_("(Empty)"))
            self.reference_text_label.add_css_class("dim-label")
            self.reference_text_label.set_direction(Gtk.TextDirection.NONE)

    def _sync_reference_action_sensitivity(self) -> None:
        """Update reference card button sensitivity from active state and busy flag."""
        has_ref = self._reference_raw_text is not None
        busy = self._reference_busy
        self.ref_copy_btn.set_sensitive(has_ref and bool(self._reference_copy_text()))
        self.ref_translate_btn.set_sensitive(
            has_ref and not busy and self._reference_can_translate
        )
        self.ref_revert_btn.set_sensitive(
            has_ref and not busy and self._reference_can_revert
        )

    def _reset_reference_scroll(self) -> None:
        """Reset vertical scroll position of the reference card to the top."""
        vadj = self.reference_scroll.get_vadjustment()
        if vadj is not None:
            vadj.set_value(0.0)

    def set_reference_text(
        self,
        original_text: Optional[str],
        *,
        title: Optional[str] = None,
        status: Optional[str] = None,
        status_css: Optional[str] = None,
        error_message: Optional[str] = None,
        can_translate: bool = True,
        can_revert: bool = True,
    ) -> None:
        """Show or hide the read-only Original Reference card above the editor."""
        prev_raw_text = self._reference_raw_text
        if self._reference_status_css:
            self.reference_status_pill.remove_css_class(self._reference_status_css)
            self._reference_status_css = None
        for cls in _REFERENCE_STATUS_CLASSES:
            self.reference_status_pill.remove_css_class(cls)

        if original_text is None:
            self._reference_raw_text = None
            self._reference_display_text = ""
            self._reference_can_translate = False
            self._reference_can_revert = False
            self.reference_card.set_visible(False)
            self.reference_title.set_text(_("Original Reference"))
            self.reference_text_label.set_text("")
            self.reference_text_label.remove_css_class("dim-label")
            self.reference_text_label.set_direction(Gtk.TextDirection.NONE)
            self._reset_reference_scroll()
            self.reference_status_pill.set_text("")
            self.reference_status_pill.set_tooltip_text("")
            self.reference_status_pill.set_visible(False)
            self._sync_reference_action_sensitivity()
            return

        self._reference_raw_text = original_text
        self._reference_can_translate = bool(can_translate)
        self._reference_can_revert = bool(can_revert)

        self.reference_title.set_text(title if title else _("Original Reference"))
        self._apply_reference_display()
        if original_text != prev_raw_text:
            self._reset_reference_scroll()

        if status:
            self.reference_status_pill.set_text(status)
            if status_css:
                self.reference_status_pill.add_css_class(status_css)
                self._reference_status_css = status_css
            self.reference_status_pill.set_tooltip_text(error_message or "")
            self.reference_status_pill.set_visible(True)
        else:
            self.reference_status_pill.set_text("")
            self.reference_status_pill.set_tooltip_text(error_message or "")
            self.reference_status_pill.set_visible(False)

        self._sync_reference_action_sensitivity()
        self.reference_card.set_visible(True)

    def clear_reference(self) -> None:
        """Hide the Original Reference card and clear stored reference state."""
        self.set_reference_text(None)

    def get_reference_text(self) -> Optional[str]:
        """Return the stored raw original reference text, or ``None`` if hidden."""
        return self._reference_raw_text

    def set_reference_busy(self, busy: bool) -> None:
        """Disable translate/revert reference actions while a translation job runs."""
        self._reference_busy = bool(busy)
        self._sync_reference_action_sensitivity()

    @Gtk.Template.Callback()
    def on_ref_copy(self, _button):
        """Copy clean display reference text (or raw fallback) safely to clipboard."""
        text = self._reference_copy_text()
        if not text:
            return
        try:
            display = self.get_display()
            if display is None:
                display = Gdk.Display.get_default()
            if display is None:
                return
            clipboard = self.get_clipboard()
            if clipboard is None:
                return
            clipboard.set(text)
        except Exception:
            return

    @Gtk.Template.Callback()
    def on_ref_translate(self, _button):
        """Request translation for the currently selected subtitle cue."""
        if self._reference_busy or not self._reference_can_translate:
            return
        self.emit("translate-cue-requested")

    @Gtk.Template.Callback()
    def on_ref_revert(self, _button):
        """Request reverting the currently selected subtitle cue to its original."""
        if self._reference_busy or not self._reference_can_revert:
            return
        self.emit("revert-cue-requested")

    @Gtk.Template.Callback()
    def on_ref_close(self, _button):
        """Request hiding the Original Reference card."""
        self.emit("close-reference-requested")

    def _on_style_selected(self, *args):
        if self._updating:
            return
        if self._format not in (SubtitleFormat.ASS, SubtitleFormat.SSA):
            return
        idx = int(self.style_row.get_selected())
        if self._style_has_mixed_sentinel:
            if idx == 0:
                return
            style_idx = idx - 1
            if not (0 <= style_idx < len(self._styles)):
                return
            style_name = self._styles[style_idx]
            prev = self._updating
            self._updating = True
            try:
                self._style_has_mixed_sentinel = False
                self.style_model.splice(0, self.style_model.get_n_items(), self._styles)
                self.style_row.set_selected(style_idx)
                self.style_row.set_subtitle("")
            finally:
                self._updating = prev
        else:
            if not (0 <= idx < len(self._styles)):
                return
            style_name = self._styles[idx]
        if style_name == self._current_selected_style:
            return
        self._current_selected_style = style_name
        if self._multi_positions:
            self.emit("multi-style-changed", list(self._multi_positions), style_name)
        elif self.current_position >= 0:
            self.emit("style-changed", self.current_position, style_name)

    def _update_duration(self):
        """Update the duration display and time subtitles."""
        start_milli = self._snap_milli(self.start_milli.get_value_as_int())
        end_milli = self._snap_milli(self.end_milli.get_value_as_int())
        start_ms = (
            self.start_hour.get_value_as_int() * 3600000
            + self.start_minute.get_value_as_int() * 60000
            + self.start_second.get_value_as_int() * 1000
            + start_milli
        )

        end_ms = (
            self.end_hour.get_value_as_int() * 3600000
            + self.end_minute.get_value_as_int() * 60000
            + self.end_second.get_value_as_int() * 1000
            + end_milli
        )

        duration_ms = max(0, end_ms - start_ms)
        duration_sec = duration_ms / 1000.0

        # Format time codes
        start_time_str = f"{self.start_hour.get_value_as_int():02d}:{self.start_minute.get_value_as_int():02d}:{self.start_second.get_value_as_int():02d}.{start_milli:03d}"
        end_time_str = f"{self.end_hour.get_value_as_int():02d}:{self.end_minute.get_value_as_int():02d}:{self.end_second.get_value_as_int():02d}.{end_milli:03d}"

        # Update subtitles
        if hasattr(self, "start_expander"):
            self.start_expander.set_subtitle(start_time_str)
        if hasattr(self, "end_expander"):
            self.end_expander.set_subtitle(end_time_str)

        self.duration_row.set_subtitle(_("%.3f seconds") % duration_sec)
        self._update_readability()

    def _update_readability(self):
        if self.current_entry is None:
            return
        start_ms = (self.start_hour.get_value_as_int() * 3600000
                    + self.start_minute.get_value_as_int() * 60000
                    + self.start_second.get_value_as_int() * 1000
                    + self._snap_milli(self.start_milli.get_value_as_int()))
        end_ms = (self.end_hour.get_value_as_int() * 3600000
                  + self.end_minute.get_value_as_int() * 60000
                  + self.end_second.get_value_as_int() * 1000
                  + self._snap_milli(self.end_milli.get_value_as_int()))
        duration_ms = end_ms - start_ms
        metrics = text_metrics(self._compose_text(), duration_ms, self._format)
        speed = (_("%.1f characters/s") % metrics.cps if metrics.cps is not None
                 else _("Reading speed unavailable"))
        lengths = ", ".join(str(n) for n in metrics.line_lengths)
        self.readability_row.set_subtitle(
            _("%(speed)s · Characters per line: %(lengths)s")
            % {"speed": speed, "lengths": lengths})

        self.readability_row.remove_css_class("warning")
        self.readability_row.remove_css_class("error")
        if self._highlight_quality_live:
            qs = self._quality_settings
            if duration_ms <= 0 or metrics.character_count == 0:
                self.readability_row.add_css_class("error")
            elif (
                (metrics.cps is not None and metrics.cps > qs.max_cps)
                or metrics.longest_line > qs.max_chars_per_line
                or metrics.line_count > qs.max_lines
                or duration_ms < qs.min_duration_ms
                or duration_ms > qs.max_duration_ms
            ):
                self.readability_row.add_css_class("warning")

    def highlight_match(self, start: int, end: int):
        """Highlight a Find & Replace match span in the clean text buffer."""
        self.clear_match_highlight()
        char_count = self.text_buffer.get_char_count()
        s = max(0, min(int(start), char_count))
        e = max(s, min(int(end), char_count))
        if e > s:
            it_s = self.text_buffer.get_iter_at_offset(s)
            it_e = self.text_buffer.get_iter_at_offset(e)
            self.text_buffer.apply_tag(self._match_tag, it_s, it_e)
            self.text_buffer.select_range(it_s, it_e)
            self.text_view.scroll_to_iter(it_s, 0.15, False, 0.0, 0.5)

    def clear_match_highlight(self):
        """Remove any Find & Replace match highlight from the text buffer."""
        start_it, end_it = self.text_buffer.get_bounds()
        self.text_buffer.remove_tag(self._match_tag, start_it, end_it)

    def _refresh_anchor_highlights(self):
        """Mark mid-line ASS override block offsets using non-mutating TextTag + TextMark."""
        start_it, end_it = self.text_buffer.get_bounds()
        self.text_buffer.remove_tag(self._anchor_tag, start_it, end_it)
        for mark in self._anchor_marks:
            if not mark.get_deleted():
                self.text_buffer.delete_mark(mark)
        self._anchor_marks = []
        if not self._tag_groups:
            return
        char_count = self.text_buffer.get_char_count()
        for group in self._tag_groups:
            if group.editor.get_block() is None:
                continue
            off = max(0, min(group.offset, char_count))
            it = self.text_buffer.get_iter_at_offset(off)
            self._anchor_marks.append(self.text_buffer.create_mark(None, it, True))
            if off < char_count:
                self.text_buffer.apply_tag(
                    self._anchor_tag, it, self.text_buffer.get_iter_at_offset(off + 1)
                )
            elif off > 0:
                self.text_buffer.apply_tag(
                    self._anchor_tag, self.text_buffer.get_iter_at_offset(off - 1), it
                )

    @Gtk.Template.Callback()
    def on_srt_bold(self, _button):
        self._wrap_srt_tag("<b>", "</b>")

    @Gtk.Template.Callback()
    def on_srt_italic(self, _button):
        self._wrap_srt_tag("<i>", "</i>")

    @Gtk.Template.Callback()
    def on_srt_underline(self, _button):
        self._wrap_srt_tag("<u>", "</u>")

    @Gtk.Template.Callback()
    def on_srt_color(self, _button):
        dialog = Gtk.ColorDialog(with_alpha=False)
        parent = self.get_root()

        def on_chosen(dlg, result):
            try:
                rgba = dlg.choose_rgba_finish(result)
            except Exception:
                return
            r = max(0, min(255, int(round(rgba.red * 255))))
            g = max(0, min(255, int(round(rgba.green * 255))))
            b = max(0, min(255, int(round(rgba.blue * 255))))
            self._wrap_srt_tag(f'<font color="#{r:02X}{g:02X}{b:02X}">', "</font>")

        dialog.choose_rgba(parent if isinstance(parent, Gtk.Window) else None, None, None, on_chosen)

    def _wrap_srt_tag(self, open_tag: str, close_tag: str):
        """Wrap selected text (or insert tag pair at cursor) for SRT/VTT."""
        if self._format not in (SubtitleFormat.SRT, SubtitleFormat.VTT):
            return
        buf = self.text_buffer
        if buf.get_has_selection():
            s_it, e_it = buf.get_selection_bounds()
            selected = buf.get_text(s_it, e_it, False)
            buf.begin_user_action()
            buf.delete(s_it, e_it)
            buf.insert(s_it, f"{open_tag}{selected}{close_tag}")
            buf.end_user_action()
        else:
            ins = buf.get_iter_at_mark(buf.get_insert())
            offset = ins.get_offset()
            buf.begin_user_action()
            buf.insert(ins, f"{open_tag}{close_tag}")
            buf.end_user_action()
            buf.place_cursor(buf.get_iter_at_offset(offset + len(open_tag)))

    def _on_text_buffer_changed(self, text_buffer):
        """Handle text buffer changes with debouncing."""
        if self._updating or self.current_position < 0:
            return

        # The group headers (line numbers/snippets) go stale as the user
        # edits text around a block's anchor; recompute them here — this
        # runs after insert/delete complete, unlike the hook-style
        # insert-text/delete-range handlers that only shift offsets.
        self._refresh_tag_group_headers()
        self._refresh_anchor_highlights()
        self._apply_text_direction()
        self._schedule_spellcheck()
        self._queue_text_change()

    def _load_tagged_text(self, text: str):
        """Split every {...} block out of ``text`` into rows.

        The buffer receives the clean text; the first block at offset 0 (if
        any) keeps its current presentation through ``self.tag_editor``,
        while every other block — line-start or mid-line — gets its own
        nested expander row in the Formatting section, titled after its
        line, with its own add-tag button and a TagEditorRows instance
        inside.
        """
        clean, anchors = split_override_blocks(text)
        leading_body = None
        group_anchors = anchors
        if anchors and anchors[0][0] == 0:
            leading_body = anchors[0][1]
            group_anchors = anchors[1:]

        self._clear_tag_groups()
        self.text_buffer.set_text(clean)
        self.tag_editor.load_body(leading_body)
        self._leading_row_count = len(self.tag_editor.get_rows())

        for offset, body in group_anchors:
            self._insert_tag_group(offset, body)
        self._refresh_tag_group_headers()
        self._refresh_anchor_highlights()

    def _refresh_tag_group_headers(self):
        """Recompute each line group's header from the current buffer text.

        Line numbers and snippets go stale as the user edits text around a
        block's anchor, so this runs after every anchor-shifting edit, not
        only at load time. The snippet is the clean text from the block's
        position to the end of its line — what the block applies to — which
        for a line-start block is the whole line.
        """
        if not self._tag_groups:
            return
        start, end = self.text_buffer.get_bounds()
        text = self.text_buffer.get_text(start, end, False)
        for group in self._tag_groups:
            if group.header.get_parent() is None:
                continue
            offset = min(group.offset, len(text))
            line_no = text.count('\n', 0, offset) + 1
            line_start = text.rfind('\n', 0, offset) + 1
            line_end = text.find('\n', offset)
            if line_end == -1:
                line_end = len(text)
            snippet = text[offset:line_end].strip()
            if len(snippet) > 40:
                snippet = snippet[:40].rstrip() + '…'
            if snippet:
                subtitle = snippet
            elif offset == line_end and line_start < line_end:
                subtitle = _("(end of line)")
            elif line_start == line_end:
                subtitle = _("(empty line)")
            else:
                subtitle = (
                    _("(end of line)")
                    if text[line_start:offset].strip()
                    else _("(empty line)")
                )
            group.header.set_title(_("Line %d tags") % line_no)
            group.header.set_subtitle(subtitle)

    def _clear_tag_groups(self):
        """Drop every per-line tag group's header and rows from the panel."""
        for group in self._tag_groups:
            group.editor.load_body(None)
            if group.header.get_parent() is not None:
                self.formatting_expander.remove(group.header)
        self._tag_groups = []

    def _on_buffer_insert_text(self, buffer, location, text, length):
        """Shift tracked block offsets past an insertion.

        Runs before the default handler inserts the text (hook signal), so
        the offsets are shifted in pre-insertion coordinates. Never emits
        text-changed; the debounced changed path recomposes.
        """
        if self._updating or not self._tag_groups:
            return
        position = location.get_offset()
        count = len(text)
        for group in self._tag_groups:
            if group.offset >= position:
                group.offset += count

    def _on_buffer_delete_range(self, buffer, start, end):
        """Shift tracked block offsets across a deletion.

        Runs before the default handler deletes (hook signal), so the range
        iterators carry pre-deletion coordinates. Offsets inside the deleted
        range clamp to the deletion start, so text edits never silently drop
        a block (tags are removed through their rows instead). Never emits
        text-changed.
        """
        if self._updating or not self._tag_groups:
            return
        position = start.get_offset()
        count = end.get_offset() - position
        for group in self._tag_groups:
            if group.offset > position:
                group.offset = max(position, group.offset - count)

    def _compose_text(self) -> str:
        """Full dialogue text: blocks spliced back into the buffer text.

        The leading block (managed by self.tag_editor) is prepended; each
        remaining group's serialized block is inserted at its tracked
        offset, in order, so the recomposed text matches the entry byte for
        byte as long as nothing was edited.
        """
        start = self.text_buffer.get_start_iter()
        end = self.text_buffer.get_end_iter()
        text = self.text_buffer.get_text(start, end, False)

        parts = []
        prev = 0
        for group in self._tag_groups:
            block = group.editor.get_block()
            if block is None:
                continue
            parts.append(text[prev:group.offset])
            parts.append(block)
            prev = group.offset
        parts.append(text[prev:])

        leading = self.tag_editor.get_block()
        return (leading or "") + ''.join(parts)

    def _queue_text_change(self):
        """Debounce a text-changed emission for the recomposed full text.

        A no-op recomposition (identical to the current entry text) never
        schedules an emission, so loading a tagged line and changing nothing
        stays silent.
        """
        if self._updating or self.current_position < 0:
            return

        text = self._compose_text()
        self._update_readability()
        if self.current_entry is not None and text == self.current_entry.text:
            # The buffer now matches the entry, so any scheduled emission is
            # obsolete (e.g. an added {} placeholder was dropped again) and
            # must not fire with its stale snapshot.
            if self._text_change_timeout_id is not None:
                GLib.source_remove(self._text_change_timeout_id)
                self._text_change_timeout_id = None
            self._pending_text = None
            return

        # Cancel any pending timeout
        if self._text_change_timeout_id is not None:
            GLib.source_remove(self._text_change_timeout_id)

        # Store the pending text
        self._pending_text = text

        # Set a new timeout (500ms delay)
        self._text_change_timeout_id = GLib.timeout_add(
            500, self._emit_text_changed
        )

    def _on_tag_editor_row_added(self, *_args):
        """Keep per-line group headers after newly added leading rows."""
        row_count = len(self.tag_editor.get_rows())
        if row_count > self._leading_row_count:
            self._reorder_tag_group_headers()
        self._leading_row_count = row_count

    def _on_tag_editor_changed(self, *args):
        """A formatting row changed: recompose and debounce as a text change."""
        row_count = len(self.tag_editor.get_rows())
        if row_count > self._leading_row_count:
            # A row was added to the leading block: move the group headers
            # after it so the leading block's rows stay together, ahead of
            # the per-line expanders (containers append only).
            self._reorder_tag_group_headers()
        self._leading_row_count = row_count
        self._update_formatting_subtitle()
        self._queue_text_change()

    def _on_tag_group_changed(self, *args):
        """A per-line group's row changed: recompose and debounce."""
        # A group whose last tag was removed drops its {} from recomposition;
        # drop the group entirely, header included, so the expander stays
        # readable and _reorder_tag_group_headers cannot resurrect it.
        for group in list(self._tag_groups):
            if group.editor.get_block() is None:
                self._prune_tag_group(group)
        self._refresh_anchor_highlights()
        self._update_formatting_subtitle()
        self._queue_text_change()

    def _update_formatting_subtitle(self):
        """Show the total tag count on the Formatting expander."""
        count = self.tag_editor.get_tag_count() + sum(
            group.editor.get_tag_count() for group in self._tag_groups)
        if count == 0:
            self.formatting_expander.set_subtitle(_("No tags"))
        elif count == 1:
            self.formatting_expander.set_subtitle(_("1 tag"))
        else:
            self.formatting_expander.set_subtitle(_("%d tags") % count)

    # --- Inline Spell Checking & BiDi Direction --------------------------------

    def _on_unrealize(self, *_args):
        self.cleanup()

    def cleanup(self) -> None:
        """Cancel pending debounce timers and release owned spell-checker resources."""
        self._cancel_pending_changes()
        if self._owns_spell_checker and self._spell_checker is not None:
            self._spell_checker.close()
            self._spell_checker = None
            self._owns_spell_checker = False
            self._spell_language = None

    def set_spellcheck_settings(
        self,
        *,
        enabled: bool,
        language: str = "auto",
        config_dir: Optional[str] = None,
        checker: Optional[SpellChecker] = None,
    ) -> None:
        """Configure inline spell checking (called by preferences wiring or tests)."""
        enabled_bool = bool(enabled)
        norm_language = (language or "auto").strip() or "auto"
        if (
            checker is None
            and enabled_bool == self._spellcheck_enabled
            and (
                not enabled_bool
                or (
                    self._spell_checker is not None
                    and norm_language == self._spell_language
                    and config_dir == self._spell_config_dir
                )
            )
        ):
            return

        self._spellcheck_enabled = enabled_bool
        if checker is not None:
            if self._owns_spell_checker and self._spell_checker is not None and self._spell_checker is not checker:
                self._spell_checker.close()
            self._spell_checker = checker
            self._owns_spell_checker = False
            self._spell_config_dir = config_dir
            self._spell_language = getattr(checker, "_requested_language", norm_language)
        elif self._spellcheck_enabled:
            if self._spell_checker is None or config_dir != self._spell_config_dir:
                if self._owns_spell_checker and self._spell_checker is not None:
                    self._spell_checker.close()
                self._spell_checker = SpellChecker(language=norm_language, config_dir=config_dir)
                self._owns_spell_checker = True
                self._spell_config_dir = config_dir
                self._spell_language = norm_language
            elif norm_language != self._spell_language:
                self._spell_checker.set_language(norm_language)
                self._spell_language = norm_language

        self._spell_click_span = None
        if not self._spellcheck_enabled or self._spell_checker is None or not self._spell_checker.is_available:
            if self._spellcheck_timeout_id is not None:
                GLib.source_remove(self._spellcheck_timeout_id)
                self._spellcheck_timeout_id = None
            self._clear_spellcheck_highlights()
            self._rebuild_inline_menu()
            return

        if self.current_entry is not None:
            self.run_spellcheck_now()

    def _clear_spellcheck_highlights(self) -> None:
        start_it, end_it = self.text_buffer.get_bounds()
        self.text_buffer.remove_tag(self._spell_error_tag, start_it, end_it)
        self._misspelled_spans = []

    def _schedule_spellcheck(self) -> None:
        if self._spellcheck_timeout_id is not None:
            GLib.source_remove(self._spellcheck_timeout_id)
            self._spellcheck_timeout_id = None
        if (
            not self._spellcheck_enabled
            or self._spell_checker is None
            or not self._spell_checker.is_available
        ):
            self._clear_spellcheck_highlights()
            return
        self._spellcheck_timeout_id = GLib.timeout_add(250, self._on_spellcheck_timeout)

    def _on_spellcheck_timeout(self) -> bool:
        self._spellcheck_timeout_id = None
        self.run_spellcheck_now()
        return False

    def run_spellcheck_now(self) -> list[tuple[int, int, str]]:
        """Run spell check immediately on the current text buffer and update error tags."""
        if self._spellcheck_timeout_id is not None:
            GLib.source_remove(self._spellcheck_timeout_id)
            self._spellcheck_timeout_id = None
        self._clear_spellcheck_highlights()
        if (
            not self._spellcheck_enabled
            or self._spell_checker is None
            or not self._spell_checker.is_available
        ):
            return []
        start_it, end_it = self.text_buffer.get_bounds()
        text = self.text_buffer.get_text(start_it, end_it, False)
        if not text:
            return []
        fmt = self._format or SubtitleFormat.SRT
        spans = self._spell_checker.find_misspelled(text, fmt)
        self._misspelled_spans = spans
        char_count = self.text_buffer.get_char_count()
        for s, e, _word in spans:
            if 0 <= s < e <= char_count:
                self.text_buffer.apply_tag(
                    self._spell_error_tag,
                    self.text_buffer.get_iter_at_offset(s),
                    self.text_buffer.get_iter_at_offset(e),
                )
        return list(spans)

    def _rebuild_inline_menu(
        self,
        spell_word: Optional[str] = None,
        suggestions: Optional[list[str]] = None,
    ) -> None:
        """Rebuild text-view extra-menu without breaking ASS Add Formatting or idle state."""
        self._inline_menu.remove_all()
        is_ass = self._format in (SubtitleFormat.ASS, SubtitleFormat.SSA)
        if spell_word:
            sugg_section = Gio.Menu()
            if suggestions:
                for suggestion in suggestions[:5]:
                    item = Gio.MenuItem.new(suggestion, None)
                    item.set_action_and_target_value(
                        "spell.replace", GLib.Variant.new_string(suggestion)
                    )
                    sugg_section.append_item(item)
            else:
                sugg_section.append(_("(No suggestions)"), "spell.no-suggestions")
            self._inline_menu.append_section(None, sugg_section)

            dict_section = Gio.Menu()
            dict_section.append(
                _('Add "%s" to Dictionary') % spell_word, "spell.add-word"
            )
            dict_section.append(_('Ignore "%s"') % spell_word, "spell.ignore-word")
            self._inline_menu.append_section(None, dict_section)

            if is_ass:
                fmt_section = Gio.Menu()
                fmt_section.append(_("Add Formatting Here"), "text-tags.add")
                self._inline_menu.append_section(None, fmt_section)
        elif is_ass:
            self._inline_menu.append(_("Add Formatting Here"), "text-tags.add")

    def _prepare_context_menu_at_offset(
        self, offset: int, *, over_text: bool = True
    ) -> None:
        """Populate extra-menu for a right-click at buffer character ``offset``."""
        if self._format in (SubtitleFormat.ASS, SubtitleFormat.SSA):
            self._inline_click_offset = offset

        if self._spellcheck_timeout_id is not None:
            self.run_spellcheck_now()

        hit: Optional[tuple[int, int, str]] = None
        if (
            self._spellcheck_enabled
            and self._spell_checker is not None
            and self._spell_checker.is_available
        ):
            for start, end, word in self._misspelled_spans:
                if start <= offset < end or (over_text and start <= offset <= end):
                    hit = (start, end, word)
                    break

        if hit is not None:
            self._spell_click_span = hit
            suggestions = self._spell_checker.suggest(hit[2], limit=5)
            self._rebuild_inline_menu(spell_word=hit[2], suggestions=suggestions)
        else:
            self._spell_click_span = None
            self._rebuild_inline_menu()

    def _on_spell_replace(self, _action, param):
        """Replace the right-clicked misspelled word with the chosen suggestion."""
        if self._spell_click_span is None or param is None:
            return
        start, end, expected_word = self._spell_click_span
        self._spell_click_span = None
        replacement = param.get_string()
        buf = self.text_buffer
        char_count = buf.get_char_count()
        if start < 0 or end > char_count or start >= end:
            self._rebuild_inline_menu()
            return
        s_it = buf.get_iter_at_offset(start)
        e_it = buf.get_iter_at_offset(end)
        if buf.get_text(s_it, e_it, False) != expected_word:
            self._rebuild_inline_menu()
            return
        buf.begin_user_action()
        buf.insert(e_it, replacement)
        buf.delete(buf.get_iter_at_offset(start), buf.get_iter_at_offset(end))
        buf.end_user_action()
        self._rebuild_inline_menu()
        self.run_spellcheck_now()

    def _on_spell_add_word(self, _action, _param):
        """Persist the right-clicked misspelled word to the user dictionary."""
        if self._spell_click_span is None or self._spell_checker is None:
            return
        word = self._spell_click_span[2]
        self._spell_click_span = None
        self._spell_checker.add_to_dictionary(word)
        self._rebuild_inline_menu()
        self.run_spellcheck_now()

    def _on_spell_ignore_word(self, _action, _param):
        """Ignore the right-clicked misspelled word for the current session."""
        if self._spell_click_span is None or self._spell_checker is None:
            return
        word = self._spell_click_span[2]
        self._spell_click_span = None
        self._spell_checker.ignore_word(word)
        self._rebuild_inline_menu()
        self.run_spellcheck_now()

    def _sync_text_toolbar_chrome(self) -> None:
        """Keep the integrated text toolbar, separator, and Direction label in sync."""
        show_srt = self.srt_format_bar.get_visible()
        show_bidi = self.bidi_controls_bar.get_visible()
        show_toolbar = show_srt or show_bidi
        self.text_toolbar.set_visible(show_toolbar)
        self.text_toolbar_sep.set_visible(show_toolbar)
        self.bidi_label_box.set_visible(show_bidi and not show_srt)

    def get_text_direction_mode(self) -> str:
        """Return active editor text direction mode: ``'auto'``, ``'ltr'``, or ``'rtl'``."""
        return self._text_direction_mode

    def set_text_direction_mode(self, mode: str) -> None:
        """Set editor text direction mode (``'auto'``, ``'ltr'``, or ``'rtl'``)."""
        if mode not in ("auto", "ltr", "rtl"):
            raise ValueError(f"Unsupported text direction mode: {mode!r}")
        self._text_direction_mode = mode
        btn_map = {
            "auto": self.dir_auto_btn,
            "ltr": self.dir_ltr_btn,
            "rtl": self.dir_rtl_btn,
        }
        target_btn = btn_map[mode]
        if not target_btn.get_active():
            prev = self._updating
            self._updating = True
            try:
                target_btn.set_active(True)
            finally:
                self._updating = prev
        self._apply_text_direction()

    @Gtk.Template.Callback()
    def on_dir_auto_toggled(self, button):
        if not self._updating and button.get_active():
            self._text_direction_mode = "auto"
            self._apply_text_direction()

    @Gtk.Template.Callback()
    def on_dir_ltr_toggled(self, button):
        if not self._updating and button.get_active():
            self._text_direction_mode = "ltr"
            self._apply_text_direction()

    @Gtk.Template.Callback()
    def on_dir_rtl_toggled(self, button):
        if not self._updating and button.get_active():
            self._text_direction_mode = "rtl"
            self._apply_text_direction()

    @Gtk.Template.Callback()
    def on_insert_rlm(self, _button):
        """Insert a Unicode Right-to-Left Mark (U+200F) at the cursor position."""
        if self.current_position < 0 or not self.text_view.get_sensitive():
            return
        buf = self.text_buffer
        ins = buf.get_iter_at_mark(buf.get_insert())
        buf.begin_user_action()
        buf.insert(ins, RLM)
        buf.end_user_action()

    def _clear_direction_tags(self) -> None:
        start_it, end_it = self.text_buffer.get_bounds()
        self.text_buffer.remove_tag(self._dir_flip_tag, start_it, end_it)

    def _apply_text_direction(self) -> None:
        """Apply per-paragraph visual alignment matching the active direction mode.

        GTK4 ``Gtk.TextView`` always resolves per-paragraph Pango auto-dir and
        interprets ``Justification.LEFT`` as paragraph start (right edge for RTL,
        left edge for LTR) and ``Justification.RIGHT`` as the opposite edge.
        We keep ``Justification.LEFT`` on the view and apply ``_dir_flip_tag``
        ONLY to lines whose Pango base direction differs from the target so
        Arabic/Hebrew lines are never inverted while SRT-tagged or neutral
        lines align cleanly.
        """
        buf = self.text_buffer
        start_it, end_it = buf.get_bounds()
        buf.remove_tag(self._dir_flip_tag, start_it, end_it)
        self.text_view.set_justification(Gtk.Justification.LEFT)

        mode = self._text_direction_mode
        text = buf.get_text(start_it, end_it, False)
        fmt = self._format or SubtitleFormat.SRT

        if mode == "rtl":
            self.text_view.set_direction(Gtk.TextDirection.RTL)
            cue_dir = "rtl"
        elif mode == "ltr":
            self.text_view.set_direction(Gtk.TextDirection.LTR)
            cue_dir = "ltr"
        else:
            cue_dir = detect_text_direction(text, fmt)
            self.text_view.set_direction(
                Gtk.TextDirection.RTL if cue_dir == "rtl" else Gtk.TextDirection.NONE
            )

        if not text:
            return

        offset = 0
        for line in text.split("\n"):
            line_len = len(line)
            if line_len > 0:
                pango_is_rtl = Pango.find_base_dir(line, -1) == Pango.Direction.RTL
                if mode == "rtl":
                    want_rtl = True
                elif mode == "ltr":
                    want_rtl = False
                else:
                    vis_dir = detect_text_direction(line, fmt)
                    if vis_dir == "rtl":
                        want_rtl = True
                    elif vis_dir == "ltr":
                        want_rtl = False
                    else:
                        want_rtl = cue_dir == "rtl"

                if want_rtl != pango_is_rtl:
                    buf.apply_tag(
                        self._dir_flip_tag,
                        buf.get_iter_at_offset(offset),
                        buf.get_iter_at_offset(offset + line_len),
                    )
            offset += line_len + 1

    # --- Adding formatting blocks (right-click) --------------------------------

    def _on_text_right_click(self, gesture, n_press, x, y):
        """Record the right-click offset and update dynamic extra-menu items.

        Runs in CAPTURE phase (without claiming) ahead of Gtk.TextView's own
        BUBBLE-phase right-click gesture so spellcheck suggestions and ASS
        Add Formatting Here reflect the clicked location before the menu opens.
        """
        buffer_x, buffer_y = self.text_view.window_to_buffer_coords(
            Gtk.TextWindowType.WIDGET, int(x), int(y)
        )
        over_text, iter_at = self.text_view.get_iter_at_location(buffer_x, buffer_y)
        self._prepare_context_menu_at_offset(iter_at.get_offset(), over_text=bool(over_text))

    def _on_inline_add_tags(self, action, param):
        """Open the add-formatting dialog at the click, selection start, or cursor."""
        if self.text_buffer.get_has_selection():
            selection_start, _selection_end = self.text_buffer.get_selection_bounds()
            offset = selection_start.get_offset()
        elif self._inline_click_offset is not None:
            offset = max(0, min(self._inline_click_offset, self.text_buffer.get_char_count()))
        else:
            offset = self.get_split_offset()
        self._inline_click_offset = None
        self._open_inline_tag_editor(offset)

    def _inline_add_target(self, offset: int):
        """The panel-side target for a block added at ``offset``: None when
        it becomes the leading rows themselves (offset 0 ahead of an empty
        leading block — its presentation at load time), otherwise the new
        group editing it."""
        if offset == 0 and self.tag_editor.get_block() is None:
            return None
        return self._insert_tag_group(offset, None)

    def _open_inline_tag_editor(self, offset: int) -> Adw.Dialog:
        """Open the dialog adding a formatting block at ``offset``.

        When text is selected starting at ``offset`` and text follows the
        selection within the cue, offers span-wrapping mode inserting matching
        closing/reset tags at selection end.
        """
        selection_end = None
        if self.text_buffer.get_has_selection():
            sel_start, sel_end = self.text_buffer.get_selection_bounds()
            if (
                sel_start.get_offset() == offset
                and sel_end.get_offset() > offset
                and sel_end.get_offset() < self.text_buffer.get_char_count()
            ):
                selection_end = sel_end.get_offset()

        target_group = self._inline_add_target(offset)
        closing_group_box: list[_TagGroup | None] = [None]

        dialog = Adw.Dialog(
            title=_("Add Formatting"),
            follows_content_size=True,
        )

        header = Adw.HeaderBar()
        header.set_title_widget(Adw.WindowTitle(
            title=_("Add Formatting"),
            subtitle=_("Changes apply immediately")))
        done_button = Gtk.Button(label=_("Done"))
        done_button.add_css_class('suggested-action')
        done_button.connect('clicked', lambda *_: dialog.close())
        header.pack_end(done_button)
        add_button = Gtk.MenuButton(
            icon_name='list-add-symbolic',
            valign=Gtk.Align.CENTER,
            tooltip_text=_('Add tag'),
            focus_on_click=False)
        add_button.add_css_class('flat')
        header.pack_start(add_button)

        content_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=24,
            margin_top=24,
            margin_bottom=24,
            margin_start=12,
            margin_end=12,
        )

        wrap_switch = None
        if selection_end is not None:
            wrap_group = Adw.PreferencesGroup()
            wrap_switch = Adw.SwitchRow(
                title=_("Wrap selection"),
                subtitle=_("Insert closing/reset tag at end of selection"),
                active=True,
            )
            wrap_group.add(wrap_switch)
            content_box.append(wrap_group)

        editor_group = Adw.PreferencesGroup()
        content_box.append(editor_group)

        clamp = Adw.Clamp(
            maximum_size=600,
            tightening_threshold=400,
            child=content_box,
        )
        scrolled = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
            propagate_natural_height=True,
            vexpand=True,
            min_content_height=240,
            max_content_height=560,
            child=clamp,
        )

        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(header)
        toolbar.set_content(scrolled)

        wrapper = Adw.Bin(child=toolbar)
        wrapper.set_layout_manager(_NaturalWidthLayout(500))
        dialog.set_child(wrapper)

        editor = TagEditorRows(editor_group)
        editor.setup_add_button(add_button)

        def sync_all(*_args):
            self._sync_inline_add(editor, target_group)
            if selection_end is not None and wrap_switch is not None:
                block = editor.get_block()
                has_trailing = selection_end < self.text_buffer.get_char_count()
                close_body = (
                    _closing_tags_body(block[1:-1])
                    if (block and wrap_switch.get_active() and has_trailing)
                    else ''
                )
                cg = closing_group_box[0]
                if close_body:
                    if cg is None:
                        closing_group_box[0] = self._insert_tag_group(
                            selection_end, close_body
                        )
                    else:
                        cg.editor.load_body(close_body)
                elif cg is not None:
                    self._prune_tag_group(cg)
                    closing_group_box[0] = None
                self._refresh_anchor_highlights()
                self._update_formatting_subtitle()
                self._queue_text_change()

        def finish_all(*_args):
            self._finish_inline_add(editor, target_group)
            cg = closing_group_box[0]
            if cg is not None and (
                editor.get_block() is None
                or cg.editor.get_block() is None
                or (wrap_switch is not None and not wrap_switch.get_active())
                or selection_end >= self.text_buffer.get_char_count()
            ):
                self._prune_tag_group(cg)
                closing_group_box[0] = None
                self._refresh_anchor_highlights()
                self._update_formatting_subtitle()
                self._queue_text_change()

        editor.connect('changed', sync_all)
        if wrap_switch is not None:
            wrap_switch.connect('notify::active', sync_all)
        dialog.connect('closed', finish_all)
        dialog.present(self.get_root() or self)
        return dialog

    def _sync_inline_add(self, editor: TagEditorRows, target_group):
        """Mirror the add-dialog's tags into its panel target; recompose.

        A group target is synced here directly (not via
        _on_tag_group_changed) so an emptied group survives while its
        dialog is still open.
        """
        block = editor.get_block()
        target = self.tag_editor if target_group is None else target_group.editor
        target.load_body(block[1:-1] if block else None)
        if target_group is None:
            self._on_tag_editor_changed()
        else:
            self._update_formatting_subtitle()
        self._refresh_anchor_highlights()
        self._queue_text_change()

    def _finish_inline_add(self, editor: TagEditorRows, target_group):
        """Drop the reserved rows/group when the dialog closed without tags.

        Recomposition matches the entry again, so the queue call cancels
        any pending emission instead of emitting.
        """
        if editor.get_block() is not None:
            return  # tags were added: everything is already live
        if target_group is None:
            self.tag_editor.load_body(None)
            self._leading_row_count = 0
        else:
            self._prune_tag_group(target_group)
        self._refresh_anchor_highlights()
        self._update_formatting_subtitle()
        self._queue_text_change()

    def _insert_tag_group(self, offset: int, body: str) -> "_TagGroup":
        """Add a tag group (nested expander + rows) for the block at ``offset``.

        Shared by the load-time split and the add-formatting dialog; keeps
        both ``_tag_groups`` and the visible headers in offset order
        (recomposition splices blocks in list order, and containers have
        no insert API, so ordering means remove-and-reappend). Adjacent
        blocks share one offset; list order follows document order.
        """
        header = Adw.ExpanderRow()
        header.set_use_markup(False)
        header.set_expanded(True)
        add_button = Gtk.MenuButton(
            icon_name='list-add-symbolic',
            valign=Gtk.Align.CENTER,
            tooltip_text=_('Add tag'),
            focus_on_click=False)
        add_button.add_css_class('flat')
        header.add_suffix(add_button)
        self.formatting_expander.add_row(header)
        editor = TagEditorRows(header)
        editor.load_body(body)
        editor.setup_add_button(add_button)
        editor.connect("changed", self._on_tag_group_changed)

        group = _TagGroup(offset=offset, header=header, editor=editor,
                          add_button=add_button)
        index = len(self._tag_groups)
        for i, existing in enumerate(self._tag_groups):
            if existing.offset > offset:
                index = i
                break
        self._tag_groups.insert(index, group)
        self._reorder_tag_group_headers()
        self._refresh_tag_group_headers()
        self._refresh_anchor_highlights()
        self._update_formatting_subtitle()
        # Queue so a group created by the add-formatting dialog recomposes
        # (and cancels any stale pending) as soon as it gains tags; at
        # load time _updating keeps this silent.
        self._queue_text_change()
        return group

    def _prune_tag_group(self, group: "_TagGroup"):
        """Drop a group's header and bookkeeping (it holds no tags)."""
        if group.header.get_parent() is not None:
            self.formatting_expander.remove(group.header)
        if group in self._tag_groups:
            self._tag_groups.remove(group)
        self._refresh_anchor_highlights()

    def _reorder_tag_group_headers(self):
        """Re-append every group header in offset order, after other rows.

        Containers append only, so reordering means removing the headers
        and adding them back; this also keeps newly added leading-block
        rows ahead of the per-line group expanders.
        """
        if not self._tag_groups:
            return
        ordered = sorted(self._tag_groups, key=lambda g: g.offset)
        for group in ordered:
            if group.header.get_parent() is not None:
                self.formatting_expander.remove(group.header)
        for group in ordered:
            if group.header.get_parent() is None:
                self.formatting_expander.add_row(group.header)

    def _emit_text_changed(self):
        """Emit the text-changed signal after debounce delay."""
        if self._pending_text is not None and self.current_position >= 0:
            self.emit("text-changed", self.current_position, self._pending_text)
            self._pending_text = None

        self._text_change_timeout_id = None
        return False  # Don't repeat the timeout

    def _on_timing_changed(self, spin_button):
        """Handle timing spin button changes with debouncing."""
        if self._updating or self.current_position < 0:
            return

        start_ms = self._snap_milli(self.start_milli.get_value_as_int())
        end_ms = self._snap_milli(self.end_milli.get_value_as_int())
        if self._format in (SubtitleFormat.ASS, SubtitleFormat.SSA):
            prev = self._updating
            self._updating = True
            try:
                if self.start_milli.get_value_as_int() != start_ms:
                    self.start_milli.set_value(start_ms)
                if self.end_milli.get_value_as_int() != end_ms:
                    self.end_milli.set_value(end_ms)
            finally:
                self._updating = prev

        # Update duration display immediately (using the snapped values)
        self._update_duration()

        # Cancel any pending timeout
        if self._timing_changed_id is not None:
            GLib.source_remove(self._timing_changed_id)

        # Create TimeCode objects
        start_time = TimeCode(
            hours=self.start_hour.get_value_as_int(),
            minutes=self.start_minute.get_value_as_int(),
            seconds=self.start_second.get_value_as_int(),
            milliseconds=start_ms,
        )

        end_time = TimeCode(
            hours=self.end_hour.get_value_as_int(),
            minutes=self.end_minute.get_value_as_int(),
            seconds=self.end_second.get_value_as_int(),
            milliseconds=end_ms,
        )

        # Store the pending values
        self._pending_timing_values = (start_time, end_time)

        # Set a new timeout (300ms delay)
        self._timing_changed_id = GLib.timeout_add(
            300, self._emit_timing_changed
        )

    def _emit_timing_changed(self):
        """Emit timing-changed signal after debounce delay."""
        if self._pending_timing_values is not None and self.current_position >= 0:
            start_time, end_time = self._pending_timing_values
            self.emit("timing-changed", self.current_position, start_time, end_time)
            self._pending_timing_values = None

        self._timing_changed_id = None
        return False  # Don't repeat the timeout

    def _on_position_changed(self, spin_button):
        """Handle position margin changes with debouncing."""
        if self._updating or (self.current_position < 0 and not self._multi_positions):
            return
        if self._format not in (SubtitleFormat.ASS, SubtitleFormat.SSA):
            return

        if self._multi_positions:
            if spin_button is self.margin_l_spin:
                self._dirty_position_fields.add("margin_l")
                self.margin_l_row.set_subtitle(self._default_margin_l_subtitle)
            elif spin_button is self.margin_r_spin:
                self._dirty_position_fields.add("margin_r")
                self.margin_r_row.set_subtitle(self._default_margin_r_subtitle)
            elif spin_button is self.margin_v_spin:
                self._dirty_position_fields.add("margin_v")
                self.margin_v_row.set_subtitle(self._default_margin_v_subtitle)
            else:
                return
            margin_l = (
                self.margin_l_spin.get_value_as_int()
                if "margin_l" in self._dirty_position_fields
                else None
            )
            margin_r = (
                self.margin_r_spin.get_value_as_int()
                if "margin_r" in self._dirty_position_fields
                else None
            )
            margin_v = (
                self.margin_v_spin.get_value_as_int()
                if "margin_v" in self._dirty_position_fields
                else None
            )
        else:
            margin_l = self.margin_l_spin.get_value_as_int()
            margin_r = self.margin_r_spin.get_value_as_int()
            margin_v = self.margin_v_spin.get_value_as_int()

        # Cancel any pending timeout
        if self._position_changed_id is not None:
            GLib.source_remove(self._position_changed_id)

        # Store the pending values
        self._pending_position_values = (margin_l, margin_r, margin_v)

        # Set a new timeout (300ms delay)
        self._position_changed_id = GLib.timeout_add(
            300, self._emit_position_changed
        )

    def _emit_position_changed(self):
        """Emit position-changed (or multi-position-changed) signal after debounce delay."""
        if self._pending_position_values is not None:
            margin_l, margin_r, margin_v = self._pending_position_values
            self._pending_position_values = None
            self._dirty_position_fields.clear()
            if self._multi_positions:
                self.emit(
                    "multi-position-changed",
                    list(self._multi_positions),
                    margin_l,
                    margin_r,
                    margin_v,
                )
            elif self.current_position >= 0:
                self.emit(
                    "position-changed",
                    self.current_position,
                    margin_l,
                    margin_r,
                    margin_v,
                )

        self._position_changed_id = None
        return False  # Don't repeat the timeout

    def _on_metadata_entry_activated(self, widget):
        """Allow committing an explicit empty value on Enter in multi-cue mode."""
        if self._multi_positions:
            self._on_metadata_changed(widget)

    def _on_metadata_changed(self, widget=None, *_args):
        """Handle ASS layer/actor/effect changes with debouncing."""
        if self._updating or (self.current_position < 0 and not self._multi_positions):
            return
        if self._format not in (SubtitleFormat.ASS, SubtitleFormat.SSA):
            return

        if self._multi_positions:
            if widget is self.layer_spin:
                self._dirty_metadata_fields.add("layer")
                self.layer_spin.set_subtitle(self._default_layer_subtitle)
            elif widget is self.actor_row:
                self._dirty_metadata_fields.add("actor")
                self.actor_row.set_title(self._default_actor_title)
            elif widget is self.effect_row:
                self._dirty_metadata_fields.add("effect")
                self.effect_row.set_title(self._default_effect_title)
            else:
                return
            layer = (
                int(round(self.layer_spin.get_value()))
                if "layer" in self._dirty_metadata_fields
                else None
            )
            actor = (
                self.actor_row.get_text()
                if "actor" in self._dirty_metadata_fields
                else None
            )
            effect = (
                self.effect_row.get_text()
                if "effect" in self._dirty_metadata_fields
                else None
            )
        else:
            layer = int(round(self.layer_spin.get_value()))
            actor = self.actor_row.get_text()
            effect = self.effect_row.get_text()

        if self._metadata_changed_id is not None:
            GLib.source_remove(self._metadata_changed_id)

        self._pending_metadata_values = (layer, actor, effect)
        self._metadata_changed_id = GLib.timeout_add(300, self._emit_metadata_changed)

    def _emit_metadata_changed(self):
        """Emit entry-metadata-changed (or multi-metadata-changed) after debounce."""
        if self._pending_metadata_values is not None:
            layer, actor, effect = self._pending_metadata_values
            self._pending_metadata_values = None
            self._dirty_metadata_fields.clear()
            if self._multi_positions:
                self.emit(
                    "multi-metadata-changed",
                    list(self._multi_positions),
                    layer,
                    actor,
                    effect,
                )
            elif self.current_position >= 0:
                self.emit(
                    "entry-metadata-changed",
                    self.current_position,
                    layer,
                    actor,
                    effect,
                )

        self._metadata_changed_id = None
        return False
