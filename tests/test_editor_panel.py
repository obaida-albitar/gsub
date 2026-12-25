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
