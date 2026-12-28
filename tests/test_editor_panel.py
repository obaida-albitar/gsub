"""GTK widget tests for the editor panel's non-tag behaviour.

Covers the document format context (style dropdown vs SRT hiding), timing
spin population and the debounced timing-changed / style-changed /
position-changed signals, and clear(). The Formatting/tag-row behaviour is
covered separately in test_tag_editor.py.

Requires a display; skipped automatically when none is available.
"""

import pytest
from gsub.models import SubtitleEntry, SubtitleFormat, TimeCode
from gsub.resources import register_resources

try:
    from gi.repository import Adw, Gdk, GLib, Gtk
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


def _entry(text="Hello", start_ms=61_500, end_ms=63_000, **kwargs):
    return SubtitleEntry(
        index=1,
        start_time=TimeCode.from_milliseconds(start_ms),
        end_time=TimeCode.from_milliseconds(end_ms),
        text=text,
        **kwargs,
    )


def _panel(fmt=SubtitleFormat.SRT, styles=None):
    from gsub.widgets.editor_panel import EditorPanel

    window = Gtk.Window()
    panel = EditorPanel()
    window.set_child(panel)
    panel.set_document_context(fmt, styles or ["Default"])
    return panel


def _pump_until(source_id_attr, panel, timeout_s=3.0):
    """Iterate the main loop until the debounce timeout fires.

    Uses a wall-clock deadline (not an iteration budget) so leftover
    sources from earlier test suites cannot starve the wait.
    """
    import time

    ctx = GLib.MainContext.default()
    deadline = time.monotonic() + timeout_s
    while getattr(panel, source_id_attr) is not None \
            and time.monotonic() < deadline:
        ctx.iteration(True)


@pytest.mark.integration
class TestDocumentContext:
    def test_srt_hides_ass_rows(self):
        panel = _panel(SubtitleFormat.SRT)
        assert panel.style_row.get_visible() is False
        assert panel.position_group.get_visible() is False

    def test_ass_shows_style_row_and_position_group(self):
        panel = _panel(SubtitleFormat.ASS, ["Default", "Title", "Signs"])
        assert panel.style_row.get_visible() is True
        assert panel.position_group.get_visible() is True
        model_names = [panel.style_model.get_string(i)
                       for i in range(panel.style_model.get_n_items())]
        assert model_names == ["Default", "Title", "Signs"]

    def test_style_list_is_replaced_between_documents(self):
        panel = _panel(SubtitleFormat.ASS, ["Default", "Title"])
        panel.set_document_context(SubtitleFormat.ASS, ["Only"])
        model_names = [panel.style_model.get_string(i)
                       for i in range(panel.style_model.get_n_items())]
        assert model_names == ["Only"]

    def test_null_style_list_falls_back_to_default(self):
        panel = _panel(SubtitleFormat.ASS, None)
        model_names = [panel.style_model.get_string(i)
                       for i in range(panel.style_model.get_n_items())]
        assert model_names == ["Default"]


@pytest.mark.integration
class TestSetEntry:
    def test_timing_spins_populated(self):
        panel = _panel()
        panel.set_entry(_entry(), 0)

        assert panel.start_minute.get_value_as_int() == 1
        assert panel.start_second.get_value_as_int() == 1
        assert panel.start_milli.get_value_as_int() == 500
        assert panel.end_second.get_value_as_int() == 3
        assert panel.end_milli.get_value_as_int() == 0

    def test_duration_and_expander_subtitles(self):
        panel = _panel()
        panel.set_entry(_entry(start_ms=61_000, end_ms=62_500), 0)

        assert panel.duration_row.get_subtitle() == "1.500 seconds"
        assert panel.start_expander.get_subtitle() == "00:01:01.000"
        assert panel.end_expander.get_subtitle() == "00:01:02.500"

    def test_becomes_sensitive(self):
        panel = _panel()
        assert panel.get_sensitive() is False
        panel.set_entry(_entry(), 0)
        assert panel.get_sensitive() is True

    def test_ass_entry_selects_style_and_margins(self):
        panel = _panel(SubtitleFormat.ASS, ["Default", "Title"])
        entry = _entry(style="Title", margin_l=12, margin_r=34, margin_v=56)

        panel.set_entry(entry, 0)

        assert panel.style_row.get_selected() == 1
        assert panel.margin_l_spin.get_value_as_int() == 12
        assert panel.margin_r_spin.get_value_as_int() == 34
        assert panel.margin_v_spin.get_value_as_int() == 56

    def test_ass_entry_with_unknown_style_falls_back_to_first(self):
        panel = _panel(SubtitleFormat.ASS, ["Default", "Title"])
        panel.set_entry(_entry(style="Missing"), 0)
        assert panel.style_row.get_selected() == 0

    def test_srt_entry_keeps_formatting_hidden(self):
        panel = _panel(SubtitleFormat.SRT)
        panel.set_entry(_entry(text="{\\i1}styled{\\i0}"), 0)
        assert panel.formatting_expander.get_visible() is False


@pytest.mark.integration
class TestTimingChangedSignal:
    def test_spin_edit_emits_debounced_timing(self):
        panel = _panel()
        panel.set_entry(_entry(start_ms=61_500, end_ms=63_000), 0)

        emitted = []
        panel.connect("timing-changed",
                      lambda w, pos, start, end: emitted.append((pos, start, end)))

        panel.start_second.set_value(9)
        panel.end_milli.set_value(250)
        _pump_until("_timing_changed_id", panel)

        assert len(emitted) == 1
        pos, start, end = emitted[0]
        assert pos == 0
        # 61.5s -> minute 1, second 9 => 69_000 ms; end 63_000 -> 63_250 ms.
        assert start.total_milliseconds == 69_500
        assert end.total_milliseconds == 63_250

    def test_loading_entry_does_not_emit(self):
        panel = _panel()
        emitted = []
        panel.connect("timing-changed",
                      lambda w, pos, start, end: emitted.append((pos, start, end)))

        panel.set_entry(_entry(), 0)
        _pump_until("_timing_changed_id", panel, timeout_s=0.4)

        assert emitted == []

    def test_no_entry_no_emission(self):
        panel = _panel()
        emitted = []
        panel.connect("timing-changed",
                      lambda w, pos, start, end: emitted.append(pos))
        panel.clear()

        panel.start_hour.set_value(2)
        _pump_until("_timing_changed_id", panel, timeout_s=0.4)

        assert emitted == []

    def test_rapid_edits_coalesce_into_one_emission(self):
        panel = _panel()
        panel.set_entry(_entry(), 0)
        emitted = []
        panel.connect("timing-changed",
                      lambda w, pos, start, end: emitted.append(start))

        panel.start_second.set_value(5)
        panel.start_second.set_value(6)
        panel.start_second.set_value(7)
        _pump_until("_timing_changed_id", panel)

        # One signal carrying the final value.
        assert len(emitted) == 1
        assert emitted[0].seconds == 7


@pytest.mark.integration
class TestStyleChangedSignal:
    def test_user_selection_emits_style(self):
        panel = _panel(SubtitleFormat.ASS, ["Default", "Title"])
        panel.set_entry(_entry(style="Default"), 0)

        emitted = []
        panel.connect("style-changed",
                      lambda w, pos, style: emitted.append((pos, style)))

        panel.style_row.set_selected(1)
        assert emitted == [(0, "Title")]

    def test_programmatic_load_does_not_emit(self):
        panel = _panel(SubtitleFormat.ASS, ["Default", "Title"])
        emitted = []
        panel.connect("style-changed",
                      lambda w, pos, style: emitted.append((pos, style)))

        panel.set_entry(_entry(style="Title"), 0)

        assert emitted == []

    def test_srt_never_emits_style(self):
        panel = _panel(SubtitleFormat.SRT)
        panel.set_entry(_entry(), 0)
        emitted = []
        panel.connect("style-changed",
                      lambda w, pos, style: emitted.append((pos, style)))

        panel.style_row.set_selected(0)

        assert emitted == []


@pytest.mark.integration
class TestPositionChangedSignal:
    def test_margin_edit_emits_debounced_position(self):
        panel = _panel(SubtitleFormat.ASS, ["Default"])
        panel.set_entry(_entry(style="Default"), 0)

        emitted = []
        panel.connect("position-changed",
                      lambda w, pos, ml, mr, mv: emitted.append((pos, ml, mr, mv)))

        panel.margin_l_spin.set_value(20)
        panel.margin_v_spin.set_value(40)
        _pump_until("_position_changed_id", panel)

        assert emitted == [(0, 20, 0, 40)]

    def test_srt_margins_do_not_emit(self):
        panel = _panel(SubtitleFormat.SRT)
        panel.set_entry(_entry(), 0)
        emitted = []
        panel.connect("position-changed",
                      lambda w, pos, ml, mr, mv: emitted.append(pos))

        panel.margin_l_spin.set_value(20)
        _pump_until("_position_changed_id", panel, timeout_s=0.4)

        assert emitted == []


@pytest.mark.integration
class TestClear:
    def test_clear_resets_everything(self):
        panel = _panel()
        panel.set_entry(_entry(), 3)

        panel.clear()

        assert panel.current_entry is None
        assert panel.current_position == -1
        assert panel.get_sensitive() is False
        start, end = panel.text_buffer.get_bounds()
        assert panel.text_buffer.get_text(start, end, False) == ""
        for spin in (panel.start_minute, panel.start_second,
                     panel.end_second, panel.end_milli):
            assert spin.get_value_as_int() == 0

    def test_pending_text_flushed_when_switching_entries(self):
        panel = _panel()
        first = _entry(text="original")
        second = _entry(text="second", start_ms=70_000, end_ms=71_000)
        panel.set_entry(first, 0)

        emitted = []
        panel.connect("text-changed",
                      lambda w, pos, text: emitted.append((pos, text)))

        # Type (schedules the debounced emission), then switch entries.
        panel.text_buffer.set_text("typed")
        assert panel._text_change_timeout_id is not None
        panel.set_entry(second, 1)

        # The pending edit was flushed for the OLD position before switching.
        assert emitted == [(0, "typed")]
        assert panel.current_position == 1


@pytest.mark.integration
class TestV9EditorPanelFeatures:
    def test_ass_metadata_and_10ms_step(self):
        panel = _panel(SubtitleFormat.ASS, ["Default"])
        assert panel.metadata_group.get_visible() is True
        assert panel.start_milli.get_adjustment().get_step_increment() == 10
        assert panel.end_milli.get_adjustment().get_step_increment() == 10

        entry = _entry(layer=3, actor="Alice", effect="Banner")
        panel.set_entry(entry, 0)
        assert int(panel.layer_spin.get_value()) == 3
        assert panel.actor_row.get_text() == "Alice"
        assert panel.effect_row.get_text() == "Banner"

        emitted = []
        panel.connect("entry-metadata-changed", lambda _w, *args: emitted.append(args))
        panel.layer_spin.set_value(5)
        panel.actor_row.set_text("Bob")
        panel.flush_pending_changes()
        assert emitted == [(0, 5, "Bob", "Banner")]

        srt_panel = _panel(SubtitleFormat.SRT)
        assert srt_panel.metadata_group.get_visible() is False
        assert srt_panel.start_milli.get_adjustment().get_step_increment() == 1

    def test_srt_formatting_toolbar_wraps_selection(self):
        panel = _panel(SubtitleFormat.SRT)
        panel.set_entry(_entry(text="hello world"), 0)
        assert panel.srt_format_bar.get_visible() is True

        buf = panel.text_buffer
        buf.select_range(buf.get_iter_at_offset(6), buf.get_iter_at_offset(11))
        panel.on_srt_bold(None)
        start, end = buf.get_bounds()
        assert buf.get_text(start, end, False) == "hello <b>world</b>"

    def test_match_highlighting_and_live_quality_css(self):
        from gsub.quality import QualitySettings

        panel = _panel(SubtitleFormat.SRT)
        panel.set_quality_settings(QualitySettings(max_chars_per_line=5), highlight_live=True)
        panel.set_entry(_entry(text="hello long world"), 0)
        assert panel.readability_row.has_css_class("warning")

        panel.highlight_match(6, 10)
        assert panel.text_buffer.get_has_selection()
        s, e = panel.text_buffer.get_selection_bounds()
        assert panel.text_buffer.get_text(s, e, False) == "long"
        panel.clear_match_highlight()

    def test_midline_anchor_tag_keeps_buffer_clean(self):
        panel = _panel(SubtitleFormat.ASS, ["Default"])
        panel.set_entry(_entry(text="hello {\\i1}world{\\i0}"), 0)
        start, end = panel.text_buffer.get_bounds()
        assert panel.text_buffer.get_text(start, end, False) == "hello world"
        assert len(panel._anchor_marks) == 2

    def test_multi_cue_mode_edits_ass_properties(self):
        panel = _panel(SubtitleFormat.ASS, ["Default", "Title"])
        e1 = _entry(text="one", style="Default", layer=1)
        e2 = _entry(text="two", style="Default", layer=1)
        panel.set_multi_entries([e1, e2], [0, 1])

        assert panel.get_sensitive() is True
        assert panel.text_view.get_sensitive() is False
        assert panel.timing_group.get_sensitive() is False

        emitted = []
        panel.connect("multi-style-changed", lambda _w, pos, s: emitted.append((pos, s)))
        panel.style_row.set_selected(1)
        assert emitted == [([0, 1], "Title")]

    def test_set_document_context_shrink_does_not_emit_style_changed(self):
        panel = _panel(SubtitleFormat.ASS, ["Default", "StyleA", "StyleB", "StyleC"])
        entry = _entry(text="hello", style="StyleC")
        panel.set_entry(entry, 0)
        assert panel.style_row.get_selected() == 3

        emitted = []
        panel.connect("style-changed", lambda _w, pos, s: emitted.append((pos, s)))

        # Deleting StyleC shrinks the list below the previously selected index.
        panel.set_document_context(SubtitleFormat.ASS, ["Default", "StyleA", "StyleB"])
        assert emitted == []
        # Missing style falls back to index 0 cleanly without emitting.
        assert panel.style_row.get_selected() == 0

        # When the active entry's style still exists at a shifted index, re-select it.
        entry2 = _entry(text="world", style="StyleB")
        panel.set_entry(entry2, 1)
        assert panel.style_row.get_selected() == 2
        panel.set_document_context(SubtitleFormat.ASS, ["Default", "StyleB"])
        assert emitted == []
        assert panel.style_row.get_selected() == 1

    def test_multi_cue_heterogeneous_fields_track_dirtiness_and_mixed_state(self):
        panel = _panel(SubtitleFormat.ASS, ["Default", "Title"])
        e0 = _entry(
            text="one", style="Default", layer=1, actor="Alice", effect="FX1",
            margin_l=10, margin_r=20, margin_v=30,
        )
        e1 = _entry(
            text="two", style="Title", layer=2, actor="Bob", effect="FX2",
            margin_l=40, margin_r=50, margin_v=60,
        )
        panel.set_multi_entries([e0, e1], [0, 1])

        # Mixed state is surfaced visually for all differing fields.
        assert panel.style_row.get_subtitle() == "Mixed values"
        assert panel.style_model.get_string(0) == "Mixed"
        assert panel.style_row.get_selected() == 0
        assert panel.margin_l_row.get_subtitle() == "Mixed values"
        assert panel.margin_r_row.get_subtitle() == "Mixed values"
        assert panel.margin_v_row.get_subtitle() == "Mixed values"
        assert panel.layer_spin.get_subtitle() == "Mixed values"
        assert "Mixed" in panel.actor_row.get_title()
        assert "Mixed" in panel.effect_row.get_title()
        assert panel.actor_row.get_text() == ""
        assert panel.effect_row.get_text() == ""

        meta_events = []
        pos_events = []
        style_events = []
        panel.connect(
            "multi-metadata-changed",
            lambda _w, pos, layer, actor, effect: meta_events.append((pos, layer, actor, effect)),
        )
        panel.connect(
            "multi-position-changed",
            lambda _w, pos, ml, mr, mv: pos_events.append((pos, ml, mr, mv)),
        )
        panel.connect(
            "multi-style-changed",
            lambda _w, pos, style: style_events.append((pos, style)),
        )

        # Editing ONLY layer leaves actor and effect as None.
        panel.layer_spin.set_value(5)
        panel.flush_pending_changes()
        assert meta_events == [([0, 1], 5, None, None)]
        assert panel.layer_spin.get_subtitle() != "Mixed values"

        # Editing ONLY actor leaves layer and effect as None.
        panel.actor_row.set_text("Alice")
        panel.flush_pending_changes()
        assert meta_events[-1] == ([0, 1], None, "Alice", None)
        assert "Mixed" not in panel.actor_row.get_title()

        # Editing ONLY margin_l leaves margin_r and margin_v as None.
        panel.margin_l_spin.set_value(99)
        panel.flush_pending_changes()
        assert pos_events == [([0, 1], 99, None, None)]
        assert panel.margin_l_row.get_subtitle() != "Mixed values"
        assert panel.margin_r_row.get_subtitle() == "Mixed values"

        # Editing two margins within one debounce emits only those two.
        panel.margin_r_spin.set_value(12)
        panel.margin_v_spin.set_value(34)
        panel.flush_pending_changes()
        assert pos_events[-1] == ([0, 1], None, 12, 34)

        # Selecting entries[0]'s style ("Default") from the mixed sentinel works.
        panel.style_row.set_selected(1)
        assert style_events == [([0, 1], "Default")]
        assert panel.style_row.get_subtitle() == ""
        assert panel.style_model.get_string(0) == "Default"
        assert panel.style_row.get_selected() == 0
        # Subsequent style change still emits normally.
        panel.style_row.set_selected(1)
        assert style_events == [([0, 1], "Default"), ([0, 1], "Title")]

        # Switching back to single-cue mode restores all default subtitles/titles.
        panel.set_entry(e0, 0)
        assert panel.style_row.get_subtitle() == ""
        assert "Mixed" not in panel.effect_row.get_title()
        assert panel.margin_v_row.get_subtitle() != "Mixed values"

    def test_ass_10ms_spinbox_upper_bound_and_display_sync(self):
        panel = _panel(SubtitleFormat.ASS, ["Default"])
        assert panel.start_milli.get_adjustment().get_upper() == 990
        assert panel.end_milli.get_adjustment().get_upper() == 990
        assert panel.start_milli.get_snap_to_ticks() is True
        assert panel.end_milli.get_snap_to_ticks() is True

        panel.set_entry(_entry(start_ms=1_000, end_ms=3_000), 0)
        emitted = []
        panel.connect(
            "timing-changed",
            lambda _w, pos, start, end: emitted.append((pos, start, end)),
        )

        # Typing/setting an unsnapped value snaps both display and emitted timing.
        panel.start_milli.set_value(125)
        assert panel.start_milli.get_value_as_int() == 120
        assert panel.start_expander.get_subtitle() == "00:00:01.120"
        assert panel.duration_row.get_subtitle() == "1.880 seconds"

        panel.flush_pending_changes()
        assert len(emitted) == 1
        assert emitted[0][1].milliseconds == 120

        # Switching to SRT restores 1 ms precision and 999 upper bound.
        panel.set_document_context(SubtitleFormat.SRT, [])
        assert panel.start_milli.get_adjustment().get_upper() == 999
        assert panel.end_milli.get_adjustment().get_upper() == 999
        assert panel.start_milli.get_snap_to_ticks() is False

    def test_tag_group_header_escapes_pango_markup(self, capfd):
        panel = _panel(SubtitleFormat.ASS, ["Default"])
        capfd.readouterr()
        panel.set_entry(_entry(text="line1\n{\\b1}Tom & Jerry <ep1>"), 0)
        err = capfd.readouterr().err

        group = panel._tag_groups[0]
        assert group.header.get_use_markup() is False
        assert group.header.get_subtitle() == "Tom & Jerry <ep1>"
        assert "Failed to set text" not in err

    def test_inline_click_offset_resets_and_falls_back_to_cursor(self, monkeypatch):
        panel = _panel(SubtitleFormat.ASS, ["Default"])
        panel.set_entry(_entry(text="a very long first subtitle line"), 0)
        panel._inline_click_offset = 25

        # Switching entries clears the stale click offset.
        panel.set_entry(_entry(text="short"), 1)
        assert panel._inline_click_offset is None

        opened = []
        monkeypatch.setattr(panel, "_open_inline_tag_editor", opened.append)

        # With no right-click offset and no selection, falls back to cursor position.
        panel.text_buffer.place_cursor(panel.text_buffer.get_iter_at_offset(3))
        panel._on_inline_add_tags(None, None)
        assert opened == [3]

        panel._inline_click_offset = 4
        panel.clear()
        assert panel._inline_click_offset is None

    def test_add_tag_menu_buttons_disable_focus_on_click_and_stay_focusable(self):
        panel = _panel(SubtitleFormat.ASS, ["Default"])
        panel.set_entry(_entry(text="line1\n{\\b1}line2"), 0)

        buttons = [panel.add_tag_button] + [group.add_button for group in panel._tag_groups]
        assert len(buttons) == 2
        for btn in buttons:
            assert btn.get_focus_on_click() is False
            child = btn.get_first_child()
            assert child is not None
            assert child.get_focus_on_click() is False
            assert child.get_focusable() is True


@pytest.mark.unit
class TestClosingTagsBody:
    def test_line_level_tags_do_not_emit_reset(self):
        from gsub.widgets.editor_panel import _closing_tags_body

        for body in (
            r"\an8",
            r"\pos(100,200)",
            r"\move(0,0,100,100)",
            r"\fad(200,200)",
            r"\fade(255,0,255,0,200,400,600)",
            r"\org(10,20)",
            r"\clip(0,0,100,100)",
            r"\iclip(0,0,100,100)",
        ):
            assert _closing_tags_body(body) == ""

        # Combined with an inline tag, only the inline tag closes.
        assert _closing_tags_body(r"\an8\b1") == r"\b0"
        # Unknown inline tag still falls back to \r.
        assert _closing_tags_body(r"\be1") == r"\r"


@pytest.mark.unit
class TestMapMatchToEditorSpan:
    def test_metadata_fields_return_none(self):
        from gsub.widgets.editor_panel import map_match_to_editor_span

        for field in ("style", "actor", "effect"):
            assert map_match_to_editor_span("hello", SubtitleFormat.ASS, field, 0, 5) is None
            assert map_match_to_editor_span("hello", SubtitleFormat.SRT, field, 0, 5) is None

    def test_ass_raw_maps_across_override_blocks_and_returns_none_inside_tags(self):
        from gsub.parsers.ass_tags import split_override_blocks
        from gsub.widgets.editor_panel import map_match_to_editor_span

        raw = r"{\i1}hello {\b1}world{\b0}"
        clean, _ = split_override_blocks(raw)
        assert clean == "hello world"

        # Match inside {\i1} ("i1" at 2..4) -> None
        assert map_match_to_editor_span(raw, SubtitleFormat.ASS, "raw", 2, 4) is None
        # Match inside {\b1} ("b1" at 13..15) -> None
        assert map_match_to_editor_span(raw, SubtitleFormat.ASS, "raw", 13, 15) is None
        # Match "world" in raw (16..21) -> (6, 11) in clean
        span = map_match_to_editor_span(raw, SubtitleFormat.ASS, "raw", 16, 21)
        assert span == (6, 11)
        assert clean[span[0]:span[1]] == "world"
        # Match spanning "o {\b1}w" (9..17) -> (4, 7) -> "o w"
        span2 = map_match_to_editor_span(raw, SubtitleFormat.ASS, "raw", 9, 17)
        assert span2 == (4, 7)
        assert clean[span2[0]:span2[1]] == "o w"

    def test_ass_visible_with_newlines_and_hard_spaces(self):
        from gsub.parsers.ass_tags import split_override_blocks
        from gsub.search import visible_text
        from gsub.widgets.editor_panel import map_match_to_editor_span

        raw = r"{\i1}Hello\Nworld\h!"
        clean, _ = split_override_blocks(raw)
        assert clean == r"Hello\Nworld\h!"
        vis = visible_text(raw, SubtitleFormat.ASS)
        assert vis == "Hello\nworld\xa0!"

        # Match "world" in visible (6..11) -> (7, 12) in clean buffer
        s_world = vis.index("world")
        span_world = map_match_to_editor_span(
            raw, SubtitleFormat.ASS, "visible", s_world, s_world + len("world")
        )
        assert span_world == (7, 12)
        assert clean[span_world[0]:span_world[1]] == "world"

        # Match "!" after \h -> (14, 15) in clean buffer
        s_bang = vis.index("!")
        span_bang = map_match_to_editor_span(
            raw, SubtitleFormat.ASS, "visible", s_bang, s_bang + 1
        )
        assert span_bang == (14, 15)
        assert clean[span_bang[0]:span_bang[1]] == "!"

        # Match "\n" -> (5, 7) covering \N in clean buffer
        s_nl = vis.index("\n")
        span_nl = map_match_to_editor_span(
            raw, SubtitleFormat.ASS, "visible", s_nl, s_nl + 1
        )
        assert span_nl == (5, 7)
        assert clean[span_nl[0]:span_nl[1]] == r"\N"

    def test_srt_visible_with_tags_and_html_entities(self):
        from gsub.search import visible_text
        from gsub.widgets.editor_panel import map_match_to_editor_span

        raw = "Hello <b>Tom &amp; Jerry</b>!"
        vis = visible_text(raw, SubtitleFormat.SRT)
        assert vis == "Hello Tom & Jerry!"

        # Match "Tom" -> (9, 12)
        s_tom = vis.index("Tom")
        span_tom = map_match_to_editor_span(
            raw, SubtitleFormat.SRT, "visible", s_tom, s_tom + 3
        )
        assert span_tom == (9, 12)
        assert raw[span_tom[0]:span_tom[1]] == "Tom"

        # Match "&" -> (13, 18) covering "&amp;"
        s_amp = vis.index("&")
        span_amp = map_match_to_editor_span(
            raw, SubtitleFormat.SRT, "visible", s_amp, s_amp + 1
        )
        assert span_amp == (13, 18)
        assert raw[span_amp[0]:span_amp[1]] == "&amp;"

        # Match "Jerry!" -> spanning </b>
        s_jerry = vis.index("Jerry!")
        span_jerry = map_match_to_editor_span(
            raw, SubtitleFormat.SRT, "visible", s_jerry, s_jerry + len("Jerry!")
        )
        assert raw[span_jerry[0]:span_jerry[1]] == "Jerry</b>!"


class _StubSpellBackend:
    """Minimal deterministic backend for EditorPanel GTK spellcheck tests."""

    def __init__(self, languages=None):
        self._languages = list(languages) if languages is not None else ["en_US"]
        self._words = {"hello", "world", "good", "say", "to", "me"}
        self._suggestions = {"helo": ["hello", "halo"], "wrld": ["world"]}
        self._lang = None
        self.list_calls = 0
        self.select_calls = 0
        self.closed = 0

    @property
    def available(self) -> bool:
        return True

    def list_languages(self) -> list[str]:
        self.list_calls += 1
        return list(self._languages)

    def dict_exists(self, lang: str) -> bool:
        return lang in self._languages

    def select_language(self, lang: str) -> bool:
        self.select_calls += 1
        self._lang = lang if lang in self._languages else None
        return self._lang is not None

    def check(self, word: str) -> bool:
        return word.lower() in self._words

    def suggest(self, word: str, limit: int = 5) -> list[str]:
        return self._suggestions.get(word, [])[:limit]

    def close(self) -> None:
        self.closed += 1


def _collect_menu_actions(menu):
    """Flatten a Gio.Menu (including nested sections) into (label, action, target)."""
    items = []
    for i in range(menu.get_n_items()):
        section = menu.get_item_link(i, "section")
        if section is not None:
            items.extend(_collect_menu_actions(section))
            continue
        label_v = menu.get_item_attribute_value(i, "label", GLib.VariantType("s"))
        act_v = menu.get_item_attribute_value(i, "action", GLib.VariantType("s"))
        tgt_v = menu.get_item_attribute_value(i, "target", GLib.VariantType("s"))
        items.append((
            label_v.get_string() if label_v else None,
            act_v.get_string() if act_v else None,
            tgt_v.get_string() if tgt_v else None,
        ))
    return items


@pytest.mark.integration
class TestEditorPanelSpellcheckAndBidi:
    def test_spellcheck_underlines_context_menu_replace_shifts_ass_tags(self, tmp_path):
        from gsub.spellcheck import SpellChecker

        checker = SpellChecker(
            language="en_US", config_dir=str(tmp_path), backend=_StubSpellBackend()
        )
        panel = _panel(SubtitleFormat.ASS, ["Default"])
        panel.set_spellcheck_settings(enabled=True, checker=checker)
        panel.set_entry(_entry(text="helo {\\i1}wrld{\\i0}"), 0)

        spans = panel.run_spellcheck_now()
        assert [(s, e, w) for s, e, w in spans] == [(0, 4, "helo"), (5, 9, "wrld")]
        # Verify error tag applied to "helo".
        it0 = panel.text_buffer.get_iter_at_offset(1)
        assert it0.has_tag(panel._spell_error_tag) is True

        # At idle, extra-menu still exposes ONLY text-tags.add (preserves ASS invariant).
        idle_menu = panel.text_view.get_extra_menu()
        assert idle_menu.get_n_items() == 1

        # Right-click over "helo" (offset 2) populates suggestions + Add/Ignore + Add Formatting.
        panel._prepare_context_menu_at_offset(2, over_text=True)
        flat = _collect_menu_actions(panel.text_view.get_extra_menu())
        actions = [a for _l, a, _t in flat]
        assert "spell.replace" in actions
        assert "spell.add-word" in actions
        assert "spell.ignore-word" in actions
        assert "text-tags.add" in actions

        # Activating replacement replaces "helo" -> "hello" and shifts the mid-line {\i1} offset!
        panel.text_view.activate_action("spell.replace", GLib.Variant.new_string("hello"))
        assert panel._compose_text() == "hello {\\i1}wrld{\\i0}"
        assert panel._tag_groups[0].offset == 6  # shifted from 5 -> 6!
        assert [(s, e, w) for s, e, w in panel._misspelled_spans] == [(6, 10, "wrld")]

        # Buffer undo restores both the original text and the mid-line tag offsets.
        panel.text_buffer.undo()
        assert panel._compose_text() == "helo {\\i1}wrld{\\i0}"
        assert [g.offset for g in panel._tag_groups] == [5, 9]
        panel.text_buffer.redo()
        assert panel._compose_text() == "hello {\\i1}wrld{\\i0}"

        # Ignore "wrld" removes its underline.
        panel.run_spellcheck_now()
        panel._prepare_context_menu_at_offset(7, over_text=True)
        panel.text_view.activate_action("spell.ignore-word", None)
        assert panel._misspelled_spans == []

    def test_spellcheck_replace_preserves_midline_ass_override_tags(self, tmp_path):
        from gsub.commands.subtitle_commands import EditTextCommand
        from gsub.models import SubtitleDocument
        from gsub.spellcheck import SpellChecker

        checker = SpellChecker(
            language="en_US", config_dir=str(tmp_path), backend=_StubSpellBackend()
        )
        panel = _panel(SubtitleFormat.ASS, ["Default"])
        panel.set_spellcheck_settings(enabled=True, checker=checker)

        # Case 1: Opening mid-line tag immediately before misspelled word.
        orig1 = "{\\i1}Helo {\\b1}wrld"
        doc1 = SubtitleDocument(format=SubtitleFormat.ASS, entries=[_entry(text=orig1)])
        panel.set_entry(doc1.entries[0], 0)
        panel.run_spellcheck_now()
        # Clean buffer: "Helo wrld"; "wrld" is at offsets 5..9 with {\b1} at offset 5.
        panel._prepare_context_menu_at_offset(6, over_text=True)
        panel.text_view.activate_action("spell.replace", GLib.Variant.new_string("world"))
        assert panel._compose_text() == "{\\i1}Helo {\\b1}world"
        assert [g.offset for g in panel._tag_groups] == [5]

        # App-level undo restores exact original text + override tags.
        cmd1 = EditTextCommand(doc1, 0, panel._compose_text())
        cmd1.execute()
        assert doc1.entries[0].text == "{\\i1}Helo {\\b1}world"
        cmd1.undo()
        assert doc1.entries[0].text == orig1

        # Case 2: Misspelled word wrapped by opening and closing mid-line tags.
        orig2 = "Say {\\i1}helo{\\i0} to me"
        doc2 = SubtitleDocument(format=SubtitleFormat.ASS, entries=[_entry(text=orig2)])
        panel.set_entry(doc2.entries[0], 0)
        panel.run_spellcheck_now()
        # Clean buffer: "Say helo to me"; "helo" is 4..8, {\i1} at 4, {\i0} at 8.
        panel._prepare_context_menu_at_offset(5, over_text=True)
        panel.text_view.activate_action("spell.replace", GLib.Variant.new_string("hello"))
        assert panel._compose_text() == "Say {\\i1}hello{\\i0} to me"
        assert [g.offset for g in panel._tag_groups] == [4, 9]

        cmd2 = EditTextCommand(doc2, 0, panel._compose_text())
        cmd2.execute()
        assert doc2.entries[0].text == "Say {\\i1}hello{\\i0} to me"
        cmd2.undo()
        assert doc2.entries[0].text == orig2

    def test_spellcheck_right_click_flushes_pending_debounce(self, tmp_path):
        from gsub.spellcheck import SpellChecker

        checker = SpellChecker(
            language="en_US", config_dir=str(tmp_path), backend=_StubSpellBackend()
        )
        panel = _panel(SubtitleFormat.SRT)
        panel.set_spellcheck_settings(enabled=True, checker=checker)
        panel.set_entry(_entry(text="hello world"), 0)
        assert panel._misspelled_spans == []

        # Edit buffer without waiting for the 250 ms spellcheck debounce.
        panel.text_buffer.set_text("hello wrld")
        assert panel._spellcheck_timeout_id is not None
        assert panel._misspelled_spans == []

        # Right-clicking over "wrld" immediately flushes the pending timer and populates suggestions.
        panel._prepare_context_menu_at_offset(7, over_text=True)
        assert panel._spellcheck_timeout_id is None
        assert panel._misspelled_spans == [(6, 10, "wrld")]
        flat = _collect_menu_actions(panel.text_view.get_extra_menu())
        assert ("world", "spell.replace", "world") in flat

        panel.text_view.activate_action("spell.replace", GLib.Variant.new_string("world"))
        start, end = panel.text_buffer.get_bounds()
        assert panel.text_buffer.get_text(start, end, False) == "hello world"

    def test_set_spellcheck_settings_skips_redundant_reinit_and_cache_clear(
        self, tmp_path, monkeypatch
    ):
        from gsub.spellcheck import SpellChecker
        from gsub.widgets import editor_panel as editor_panel_mod

        backend = _StubSpellBackend(languages=["en_US", "fr_FR"])
        created = []

        def fake_checker(language="auto", config_dir=None):
            sc = SpellChecker(language=language, config_dir=config_dir, backend=backend)
            sc._owns_backend = True
            created.append(sc)
            return sc

        monkeypatch.setattr(editor_panel_mod, "SpellChecker", fake_checker)

        panel = _panel(SubtitleFormat.SRT)
        cfg = str(tmp_path)

        # Repeated disabled calls are a no-op and never initialize Enchant.
        panel.set_spellcheck_settings(enabled=False, language="en_US", config_dir=cfg)
        assert created == []
        assert backend.list_calls == 0

        # Enabling initializes once and populates cache on check.
        panel.set_spellcheck_settings(enabled=True, language="en_US", config_dir=cfg)
        panel.set_entry(_entry(text="hello wrld"), 0)
        panel.run_spellcheck_now()
        assert len(created) == 1
        assert backend.list_calls == 1
        assert backend.select_calls == 1
        assert "hello" in created[0]._cache

        # Unchanged calls (e.g. unrelated preference edits) skip re-enumeration and keep cache.
        panel.set_spellcheck_settings(enabled=True, language="en_US", config_dir=cfg)
        panel.set_spellcheck_settings(enabled=True, language=" en_US ", config_dir=cfg)
        assert len(created) == 1
        assert backend.list_calls == 1
        assert backend.select_calls == 1
        assert "hello" in created[0]._cache

        # Toggling off and back on with same language/config keeps cache without re-listing.
        panel.set_spellcheck_settings(enabled=False, language="en_US", config_dir=cfg)
        panel.set_spellcheck_settings(enabled=True, language="en_US", config_dir=cfg)
        assert len(created) == 1
        assert backend.list_calls == 1
        assert "hello" in created[0]._cache

        # Actually changing language re-resolves via set_language.
        panel.set_spellcheck_settings(enabled=True, language="fr_FR", config_dir=cfg)
        assert len(created) == 1
        assert backend.list_calls == 2
        assert created[0].active_language == "fr_FR"

        panel.cleanup()
        assert backend.closed == 1

    def test_unrealize_and_cleanup_cancel_timers_and_close_owned_checker(
        self, tmp_path, monkeypatch
    ):
        from gsub.spellcheck import SpellChecker
        from gsub.widgets import editor_panel as editor_panel_mod
        from gsub.widgets.editor_panel import EditorPanel

        backend = _StubSpellBackend()

        def fake_checker(language="auto", config_dir=None):
            sc = SpellChecker(language=language, config_dir=config_dir, backend=backend)
            sc._owns_backend = True
            return sc

        monkeypatch.setattr(editor_panel_mod, "SpellChecker", fake_checker)

        win = Gtk.Window()
        panel = EditorPanel()
        win.set_child(panel)
        panel.set_document_context(SubtitleFormat.SRT, [])
        panel.set_spellcheck_settings(enabled=True, language="en_US", config_dir=str(tmp_path))
        panel.set_entry(_entry(text="hello"), 0)

        win.present()
        ctx = GLib.MainContext.default()
        for _ in range(10):
            ctx.iteration(False)

        # Schedule both text-change and spellcheck timers before tearing down the window.
        panel.text_buffer.set_text("hello wrld")
        assert panel._spellcheck_timeout_id is not None
        assert panel._text_change_timeout_id is not None

        win.destroy()
        for _ in range(5):
            ctx.iteration(False)

        assert panel._spellcheck_timeout_id is None
        assert panel._text_change_timeout_id is None
        assert panel._spell_checker is None
        assert backend.closed == 1

        # Idempotent direct cleanup call is safe.
        panel.cleanup()
        assert backend.closed == 1

    def test_spellcheck_add_to_dictionary_persists(self, tmp_path):
        from gsub.spellcheck import SpellChecker

        cfg = str(tmp_path / "cfg")
        checker = SpellChecker(language="en_US", config_dir=cfg, backend=_StubSpellBackend())
        panel = _panel(SubtitleFormat.SRT)
        panel.set_spellcheck_settings(enabled=True, checker=checker)
        panel.set_entry(_entry(text="<i>helo</i> good"), 0)

        assert panel.run_spellcheck_now() == [(3, 7, "helo")]
        panel._prepare_context_menu_at_offset(4, over_text=True)
        panel.text_view.activate_action("spell.add-word", None)
        assert panel._misspelled_spans == []
        assert checker.check_word("helo") is True

    def test_rtl_direction_alignment_never_inverts_arabic_and_handles_srt_tags(self):
        from gsub.widgets.editor_panel import EditorPanel

        win = Gtk.Window()
        win.set_default_size(500, 300)
        panel = EditorPanel()
        win.set_child(panel)
        panel.set_document_context(SubtitleFormat.SRT, [])
        panel.set_entry(
            _entry(text="مرحبا بالعالم!\n<i>مرحبا بالعالم!</i>\n123..."), 0
        )
        win.present()
        ctx = GLib.MainContext.default()
        for _ in range(15):
            ctx.iteration(False)

        buf = panel.text_buffer
        tv = panel.text_view
        lines = ["مرحبا بالعالم!", "<i>مرحبا بالعالم!</i>", "123..."]
        offsets = [0, len(lines[0]) + 1, len(lines[0]) + 1 + len(lines[1]) + 1]

        def line_max_x(idx):
            off = offsets[idx]
            return max(
                tv.get_iter_location(buf.get_iter_at_offset(off + k)).x
                for k in range(len(lines[idx]) + 1)
            )

        # Auto mode: pure Arabic AND SRT-tagged Arabic right-align (not inverted!).
        assert panel.get_text_direction_mode() == "auto"
        assert not buf.get_iter_at_offset(offsets[0]).has_tag(panel._dir_flip_tag)
        assert buf.get_iter_at_offset(offsets[1]).has_tag(panel._dir_flip_tag)
        assert line_max_x(0) > 200
        assert line_max_x(1) > 200

        # Forced RTL mode: all 3 lines align right; Arabic still NOT inverted!
        panel.set_text_direction_mode("rtl")
        for _ in range(10):
            ctx.iteration(False)
        assert panel.dir_rtl_btn.get_active() is True
        assert not buf.get_iter_at_offset(offsets[0]).has_tag(panel._dir_flip_tag)
        assert buf.get_iter_at_offset(offsets[1]).has_tag(panel._dir_flip_tag)
        assert buf.get_iter_at_offset(offsets[2]).has_tag(panel._dir_flip_tag)
        assert line_max_x(0) > 200
        assert line_max_x(1) > 200
        assert line_max_x(2) > 200

        # Forced LTR mode: pure Arabic gets flipped to left alignment.
        panel.set_text_direction_mode("ltr")
        for _ in range(10):
            ctx.iteration(False)
        assert panel.dir_ltr_btn.get_active() is True
        assert buf.get_iter_at_offset(offsets[0]).has_tag(panel._dir_flip_tag)
        assert not buf.get_iter_at_offset(offsets[1]).has_tag(panel._dir_flip_tag)
        win.destroy()

    def test_insert_rlm_button_inserts_u200f_at_cursor(self):
        panel = _panel(SubtitleFormat.SRT)
        panel.set_entry(_entry(text="مرحبا!"), 0)
        buf = panel.text_buffer
        buf.place_cursor(buf.get_end_iter())
        panel.on_insert_rlm(None)
        s, e = buf.get_bounds()
        assert buf.get_text(s, e, False) == "مرحبا!\u200f"

    def test_unified_text_toolbar_chrome_syncs_across_formats_and_multi_select(self):
        # ASS: Direction caption shown on left, SRT format bar hidden.
        panel = _panel(SubtitleFormat.ASS, styles=["Default"])
        e1 = _entry(text="Hello")
        e2 = _entry(text="World")
        panel.set_entry(e1, 0)
        assert panel.text_toolbar.get_visible() is True
        assert panel.text_toolbar_sep.get_visible() is True
        assert panel.srt_format_bar.get_visible() is False
        assert panel.bidi_controls_bar.get_visible() is True
        assert panel.bidi_label_box.get_visible() is True

        # Multi-select: entire integrated toolbar + separator hide cleanly.
        panel.set_multi_entries([e1, e2], [0, 1])
        assert panel.text_toolbar.get_visible() is False
        assert panel.text_toolbar_sep.get_visible() is False
        assert panel.bidi_label_box.get_visible() is False

        # SRT: SRT format bar replaces the Direction caption on the left.
        panel.set_document_context(SubtitleFormat.SRT, [])
        panel.set_entry(e1, 0)
        assert panel.text_toolbar.get_visible() is True
        assert panel.text_toolbar_sep.get_visible() is True
        assert panel.srt_format_bar.get_visible() is True
        assert panel.bidi_controls_bar.get_visible() is True
        assert panel.bidi_label_box.get_visible() is False

    def test_nested_expander_row_arrow_css_resets_collapsed_children(self):
        from pathlib import Path

        css = (Path(__file__).resolve().parent.parent / "data" / "style.css").read_text(
            encoding="utf-8"
        )
        assert (
            "row.expander:checked row.expander:not(:checked) > box > list > row.header "
            "image.expander-row-arrow:dir(ltr)"
        ) in css
        assert (
            "row.expander:checked row.expander:not(:checked) > box > list > row.header "
            "image.expander-row-arrow:dir(rtl)"
        ) in css
        assert "-gtk-icon-transform: rotate(0.5turn);" in css
        assert "-gtk-icon-transform: rotate(-0.5turn);" in css


@pytest.mark.integration
class TestInlineTagDialogAndHeaders:
    @staticmethod
    def _find_descendant(widget, predicate):
        if predicate(widget):
            return widget
        child = widget.get_first_child()
        while child is not None:
            found = TestInlineTagDialogAndHeaders._find_descendant(child, predicate)
            if found is not None:
                return found
            child = child.get_next_sibling()
        return None

    @staticmethod
    def _pump(ms=80):
        import time

        ctx = GLib.MainContext.default()
        deadline = time.monotonic() + ms / 1000.0
        while time.monotonic() < deadline:
            while ctx.iteration(False):
                pass
            time.sleep(0.01)

    def test_inline_tag_dialog_follows_content_size_grows_and_caps(self):
        from gsub.widgets.editor_panel import EditorPanel

        win = Adw.Window()
        win.set_default_size(1200, 800)
        panel = EditorPanel()
        win.set_content(panel)
        panel.set_document_context(SubtitleFormat.ASS, ["Default"])
        panel.set_entry(_entry(text="hello world"), 0)
        win.present()
        self._pump(80)

        dialog = panel._open_inline_tag_editor(0)
        try:
            assert isinstance(dialog, Adw.Dialog)
            assert dialog.get_follows_content_size() is True

            wrapper = dialog.get_child()
            assert isinstance(wrapper, Adw.Bin)

            # Natural width >= 500 without inflating minimum width.
            min_w, nat_w, _, _ = wrapper.measure(Gtk.Orientation.HORIZONTAL, -1)
            assert nat_w >= 500
            assert min_w < 500

            scrolled = self._find_descendant(
                wrapper, lambda w: isinstance(w, Gtk.ScrolledWindow)
            )
            assert scrolled is not None
            assert scrolled.get_propagate_natural_height() is True
            assert scrolled.get_min_content_height() == 240
            assert scrolled.get_max_content_height() == 560

            add_btn = self._find_descendant(
                wrapper,
                lambda w: (
                    isinstance(w, Gtk.MenuButton)
                    and w.get_icon_name() == "list-add-symbolic"
                ),
            )
            assert add_btn is not None

            def measure_height():
                self._pump(60)
                _min_h, nat_h, _, _ = wrapper.measure(Gtk.Orientation.VERTICAL, nat_w)
                _s_min, s_nat, _, _ = scrolled.measure(Gtk.Orientation.VERTICAL, nat_w)
                return nat_h, s_nat

            h0, s0 = measure_height()
            assert s0 == 240

            # Add tags across 0 -> 1 -> 3 -> 6 -> 12 and verify dynamic growth and cap.
            tag_actions = [
                "tag-add.bold",
                "tag-add.move",
                "tag-add.position",
                "tag-add.italic",
                "tag-add.size",
                "tag-add.blur",
                "tag-add.underline",
                "tag-add.strikeout",
                "tag-add.border-width",
                "tag-add.shadow-depth",
                "tag-add.scale-x",
                "tag-add.scale-y",
            ]
            heights = {0: (h0, s0)}
            for idx, action_name in enumerate(tag_actions, start=1):
                add_btn.activate_action(action_name, None)
                if idx in (1, 3, 6, 12):
                    heights[idx] = measure_height()

            assert heights[0][0] <= heights[1][0]
            assert heights[1][0] < heights[3][0]
            assert heights[3][0] < heights[6][0]
            assert heights[6][0] < heights[12][0]
            # At 12 tags, ScrolledWindow caps natural height at max_content_height (560).
            assert heights[12][1] == 560

            # Adding even more tags does not grow past the cap.
            add_btn.activate_action("tag-add.rot-z", None)
            add_btn.activate_action("tag-add.rot-x", None)
            h14, s14 = measure_height()
            assert s14 == 560
            assert h14 == heights[12][0]
        finally:
            dialog.close()
            self._pump(40)
            win.destroy()

    def test_wrap_selection_skips_end_of_cue_and_wraps_mid_cue_and_line1(self):
        from gsub.widgets.editor_panel import EditorPanel

        win = Adw.Window()
        win.set_default_size(1000, 700)
        panel = EditorPanel()
        win.set_content(panel)
        panel.set_document_context(SubtitleFormat.ASS, ["Default"])
        win.present()
        self._pump(60)

        def find_add_button(dlg):
            return self._find_descendant(
                dlg.get_child(),
                lambda w: (
                    isinstance(w, Gtk.MenuButton)
                    and w.get_icon_name() == "list-add-symbolic"
                ),
            )

        def find_wrap_switch(dlg):
            return self._find_descendant(
                dlg.get_child(),
                lambda w: isinstance(w, Adw.SwitchRow) and w.get_title() == "Wrap selection",
            )

        try:
            # 1. Mid-cue selection wraps with closing/reset tag and renders reset row cleanly.
            panel.set_entry(_entry(text="hello world"), 0)
            buf = panel.text_buffer
            buf.select_range(buf.get_iter_at_offset(0), buf.get_iter_at_offset(5))
            dlg = panel._open_inline_tag_editor(0)
            wrap_sw = find_wrap_switch(dlg)
            assert wrap_sw is not None and wrap_sw.get_active() is True
            find_add_button(dlg).activate_action("tag-add.primary-color", None)
            assert panel._compose_text() == "{\\c&HFFFFFF&}hello{\\c} world"
            assert len(panel._tag_groups) == 1
            closing = panel._tag_groups[0]
            assert closing.header.get_title() == "Line 1 tags"
            assert closing.header.get_subtitle() == "world"
            assert closing.editor.get_rows()[0].get_title() == "Reset Colour"

            # Toggling Wrap selection off removes the closing tag; back on restores it.
            wrap_sw.set_active(False)
            assert panel._compose_text() == "{\\c&HFFFFFF&}hello world"
            assert panel._tag_groups == []
            wrap_sw.set_active(True)
            assert panel._compose_text() == "{\\c&HFFFFFF&}hello{\\c} world"
            dlg.close()
            self._pump(40)

            # 2. Selection ending at end of cue skips redundant closing tag entirely.
            panel.set_entry(_entry(text="hello world"), 0)
            buf.select_range(buf.get_iter_at_offset(6), buf.get_iter_at_offset(11))
            dlg = panel._open_inline_tag_editor(6)
            assert find_wrap_switch(dlg) is None
            find_add_button(dlg).activate_action("tag-add.bold", None)
            assert panel._compose_text() == "hello {\\b1}world"
            assert len(panel._tag_groups) == 1
            assert panel._tag_groups[0].offset == 6
            dlg.close()
            self._pump(40)

            # 3. Selection ending at end of line 1 on a multi-line cue DOES wrap so line 2
            #    doesn't inherit formatting, and labels the closing group "(end of line)".
            panel.set_entry(_entry(text="line one\nline two"), 0)
            buf.select_range(buf.get_iter_at_offset(0), buf.get_iter_at_offset(8))
            dlg = panel._open_inline_tag_editor(0)
            assert find_wrap_switch(dlg) is not None
            find_add_button(dlg).activate_action("tag-add.bold", None)
            assert panel._compose_text() == "{\\b1}line one{\\b0}\nline two"
            assert len(panel._tag_groups) == 1
            assert panel._tag_groups[0].offset == 8
            assert panel._tag_groups[0].header.get_title() == "Line 1 tags"
            assert panel._tag_groups[0].header.get_subtitle() == "(end of line)"
            dlg.close()
            self._pump(40)

            # 4. Selection ending at end of line 2 (end of cue) skips closing tag.
            panel.set_entry(_entry(text="line one\nline two"), 0)
            buf.select_range(buf.get_iter_at_offset(9), buf.get_iter_at_offset(17))
            dlg = panel._open_inline_tag_editor(9)
            assert find_wrap_switch(dlg) is None
            find_add_button(dlg).activate_action("tag-add.italic", None)
            assert panel._compose_text() == "line one\n{\\i1}line two"
            assert len(panel._tag_groups) == 1
            dlg.close()
            self._pump(40)
        finally:
            win.destroy()

    def test_tag_group_header_distinguishes_end_of_line_from_empty_line(self):
        panel = _panel(SubtitleFormat.ASS, ["Default"])

        # Genuinely empty line 2 -> "(empty line)".
        panel.set_entry(_entry(text="line1\n{\\b1}\nline3"), 0)
        assert len(panel._tag_groups) == 1
        assert panel._tag_groups[0].header.get_title() == "Line 2 tags"
        assert panel._tag_groups[0].header.get_subtitle() == "(empty line)"

        # Tag anchored at end of non-empty line 1 (multi-line) -> "(end of line)".
        panel.set_entry(_entry(text="{\\b1}line1{\\b0}\nline2"), 0)
        assert len(panel._tag_groups) == 1
        assert panel._tag_groups[0].header.get_title() == "Line 1 tags"
        assert panel._tag_groups[0].header.get_subtitle() == "(end of line)"

        # Mid-line tag shows following snippet; deleting trailing text makes it "(end of line)".
        panel.set_entry(_entry(text="{\\b1}hello{\\b0} world"), 0)
        assert len(panel._tag_groups) == 1
        assert panel._tag_groups[0].header.get_title() == "Line 1 tags"
        assert panel._tag_groups[0].header.get_subtitle() == "world"

        buf = panel.text_buffer
        buf.delete(buf.get_iter_at_offset(5), buf.get_end_iter())
        assert panel._tag_groups[0].header.get_subtitle() == "(end of line)"

        # Deleting the remaining line text turns "(end of line)" into "(empty line)".
        buf.delete(buf.get_start_iter(), buf.get_end_iter())
        assert panel._tag_groups[0].header.get_subtitle() == "(empty line)"

        # Typing on the empty line shifts the anchor to end of the non-empty line.
        buf.insert(buf.get_start_iter(), "typed")
        assert panel._tag_groups[0].header.get_subtitle() == "(end of line)"
