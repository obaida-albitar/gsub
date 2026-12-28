"""GTK widget tests for the visual ASS override-tag editor and clean list.

Covers the editor panel's Formatting expander (tag rows, recomposition, the
no-op-load silence invariant, SRT hiding) and the subtitle list's clean-text
display/search. Requires a display; skipped automatically when none is
available.
"""

import pytest
from gsub.models import SubtitleDocument, SubtitleEntry, SubtitleFormat, TimeCode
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

EXAMPLE_TEXT = (
    '{\\fnGeorgia\\fs12\\shad1\\blur1\\bord.1\\3c&HC85695&\\c&H25292D&'
    '\\4c&H5AF786&\\pos(338,103)}الحلقة 13'
)

# A real dialogue line from a user's file: a leading block plus a {\fs22}
# block starting the SECOND line (the \N is already a real newline in the
# entry model). The RTL text is intentional — mind the byte order.
USER_LINE = (
    '{\\fad(860,920)\\pos(450,265)\\fnTimes New Roman\\b1\\fs14\\shad0\\blur4'
    '\\bord1\\3c&H383E3F&}أستاذة في أكاديميّة ريغاردين السّحريّة'
    '\n{\\fs22}إيليزا نوسفيرات'
)
USER_LEAD = (
    '{\\fad(860,920)\\pos(450,265)\\fnTimes New Roman\\b1\\fs14\\shad0\\blur4'
    '\\bord1\\3c&H383E3F&}'
)
USER_LINE_1 = 'أستاذة في أكاديميّة ريغاردين السّحريّة'
USER_LINE_2 = 'إيليزا نوسفيرات'


def _make_entry(text, index=1):
    return SubtitleEntry(
        index=index,
        start_time=TimeCode(0, 0, 1, 0),
        end_time=TimeCode(0, 0, 3, 0),
        text=text,
        style='Default',
    )


def _make_panel(fmt=SubtitleFormat.ASS):
    from gsub.widgets.editor_panel import EditorPanel

    window = Gtk.Window()
    panel = EditorPanel()
    window.set_child(panel)
    panel.set_document_context(fmt, ['Default'])
    return panel


def _wait_debounce(panel):
    """Iterate the main loop until the pending text change is emitted."""
    ctx = GLib.MainContext.default()
    deadline = 20
    while panel._text_change_timeout_id is not None and deadline > 0:
        ctx.iteration(True)
        deadline -= 1


def _find_row(panel, title):
    for row in panel.tag_editor.get_rows():
        if row.get_title() == title:
            return row
    return None


def _find_trash_button(widget):
    """Locate the row's user-trash-symbolic remove button in the widget tree."""
    if isinstance(widget, Gtk.Button) and widget.get_icon_name() == 'user-trash-symbolic':
        return widget
    child = widget.get_first_child()
    while child is not None:
        found = _find_trash_button(child)
        if found is not None:
            return found
        child = child.get_next_sibling()
    return None


def _find_spinbuttons(widget):
    """All Gtk.SpinButton children of ``widget``, in widget order."""
    found = []
    child = widget.get_first_child()
    while child is not None:
        if isinstance(child, Gtk.SpinButton):
            found.append(child)
        found.extend(_find_spinbuttons(child))
        child = child.get_next_sibling()
    return found


def _buffer_text(panel):
    start = panel.text_buffer.get_start_iter()
    end = panel.text_buffer.get_end_iter()
    return panel.text_buffer.get_text(start, end, False)


class TestEditorPanelTagEditing:
    def test_set_entry_shows_clean_text_and_tag_rows(self):
        panel = _make_panel()
        panel.set_entry(_make_entry(EXAMPLE_TEXT), 0)

        assert _buffer_text(panel) == 'الحلقة 13'
        assert panel.formatting_expander.get_visible()
        # One row per tag: fn, fs, shad, blur, bord, 3c, c, 4c, pos.
        assert len(panel.tag_editor.get_rows()) == 9
        assert panel.formatting_expander.get_subtitle() == '9 tags'

    def test_no_op_load_emits_nothing_and_roundtrips(self):
        panel = _make_panel()
        emitted = []
        panel.connect('text-changed', lambda w, p, t: emitted.append(t))
        panel.set_entry(_make_entry(EXAMPLE_TEXT), 0)

        assert panel._compose_text() == EXAMPLE_TEXT
        ctx = GLib.MainContext.default()
        for _ in range(10):
            ctx.iteration(False)
        assert emitted == []

    def test_plain_ass_line_keeps_formatting_visible(self):
        panel = _make_panel()
        entry = _make_entry('plain line')
        panel.set_entry(entry, 0)

        assert panel.formatting_expander.get_visible()
        assert panel.tag_editor.get_rows() == []
        assert panel.formatting_expander.get_subtitle() == 'No tags'
        assert _buffer_text(panel) == 'plain line'
        assert panel._compose_text() == 'plain line'

    def test_srt_document_hides_formatting(self):
        panel = _make_panel(fmt=SubtitleFormat.SRT)
        emitted = []
        panel.connect('text-changed', lambda w, p, t: emitted.append(t))
        panel.set_entry(_make_entry(EXAMPLE_TEXT), 0)

        assert not panel.formatting_expander.get_visible()
        # SRT keeps the raw text (blocks included) in the buffer.
        assert _buffer_text(panel) == EXAMPLE_TEXT
        ctx = GLib.MainContext.default()
        for _ in range(10):
            ctx.iteration(False)
        assert emitted == []

    def test_fs_edit_emits_recomposed_text(self):
        panel = _make_panel()
        emitted = []
        panel.connect('text-changed', lambda w, p, t: emitted.append((p, t)))
        panel.set_entry(_make_entry(EXAMPLE_TEXT), 0)

        row = _find_row(panel, 'Size')
        assert isinstance(row, Adw.SpinRow)
        row.set_value(48)
        _wait_debounce(panel)

        assert len(emitted) == 1
        position, text = emitted[0]
        assert position == 0
        assert '\\fs48' in text
        assert '\\pos(338,103)' in text
        assert '\\3c&HC85695&' in text
        assert text.endswith('الحلقة 13')

        # Full round-trip: the recomposed text parses to the same tags with
        # the edit applied.
        from gsub.parsers.ass_tags import extract_override_tags

        tags = {t.name: t for t in extract_override_tags(text)}
        assert tags['fs'].args == ['48']
        assert tags['pos'].args == ['338', '103']
        assert tags['3c'].args == ['&HC85695&']

    def test_removing_a_tag_drops_exactly_that_tag(self):
        panel = _make_panel()
        emitted = []
        panel.connect('text-changed', lambda w, p, t: emitted.append(t))
        panel.set_entry(_make_entry(EXAMPLE_TEXT), 0)

        row = _find_row(panel, 'Blur')
        button = _find_trash_button(row)
        button.emit('clicked')
        _wait_debounce(panel)

        assert len(emitted) == 1
        text = emitted[0]
        assert '\\blur1' not in text
        assert '\\shad1' in text
        assert '\\bord.1' in text
        assert panel.formatting_expander.get_subtitle() == '8 tags'

    def test_adding_bold_inserts_tag(self):
        panel = _make_panel()
        emitted = []
        panel.connect('text-changed', lambda w, p, t: emitted.append(t))
        panel.set_entry(_make_entry(EXAMPLE_TEXT), 0)

        panel.tag_editor.add_tag('\\b1')
        _wait_debounce(panel)

        assert emitted and '\\b1' in emitted[-1]
        assert '\\pos(338,103)' in emitted[-1]
        assert panel.formatting_expander.get_subtitle() == '10 tags'

    def test_switch_row_toggles_bold(self):
        panel = _make_panel()
        panel.set_entry(_make_entry('{\\b1}bold text'), 0)

        row = _find_row(panel, 'Bold')
        assert isinstance(row, Adw.SwitchRow)
        assert row.get_active()
        emitted = []
        panel.connect('text-changed', lambda w, p, t: emitted.append(t))
        row.set_active(False)
        _wait_debounce(panel)

        assert emitted and emitted[-1] == '{\\b0}bold text'

    def test_color_row_roundtrip(self):
        panel = _make_panel()
        panel.set_entry(_make_entry('{\\3c&HC85695&}text'), 0)

        row = _find_row(panel, 'Outline (3c)')
        assert row is not None
        # Untouched: byte-exact round-trip including the original spelling.
        assert panel._compose_text() == '{\\3c&HC85695&}text'

    def test_unknown_tag_edited_raw(self):
        panel = _make_panel()
        emitted = []
        panel.connect('text-changed', lambda w, p, t: emitted.append(t))
        panel.set_entry(_make_entry('{\\t(\\fs20,\\fs30,1)}text'), 0)

        rows = panel.tag_editor.get_rows()
        assert len(rows) == 1
        assert isinstance(rows[0], Adw.EntryRow)
        assert rows[0].get_text() == '\\t(\\fs20,\\fs30,1)'

        rows[0].set_text('\\t(\\fs30,\\fs40,1)')
        _wait_debounce(panel)
        assert emitted[-1] == '{\\t(\\fs30,\\fs40,1)}text'

        # Invalid input (unbalanced parenthesis) keeps the last good value.
        rows[0].set_text('\\t(\\fs30,\\fs40,1')
        _wait_debounce(panel)
        assert emitted[-1] == '{\\t(\\fs30,\\fs40,1)}text'

    def test_midline_block_becomes_its_own_group(self):
        panel = _make_panel()
        panel.set_entry(_make_entry('{\\b1}before{\\i1}after'), 0)

        # The buffer holds clean text only; BOTH blocks are in the rows.
        assert _buffer_text(panel) == 'beforeafter'
        assert panel.tag_editor.get_block() == '{\\b1}'
        assert len(panel._tag_groups) == 1
        assert panel._tag_groups[0].offset == 6  # after "before"
        assert panel._tag_groups[0].editor.get_block() == '{\\i1}'
        assert panel._compose_text() == '{\\b1}before{\\i1}after'

    def test_user_line_two_clean_lines_two_groups(self):
        """The reported line: {\fs22} starts line 2, so it gets its own group."""
        panel = _make_panel()
        emitted = []
        panel.connect('text-changed', lambda w, p, t: emitted.append(t))
        panel.set_entry(_make_entry(USER_LINE), 0)

        # The buffer shows clean text on every line — no braces at all.
        assert _buffer_text(panel) == USER_LINE_1 + '\n' + USER_LINE_2
        assert '{' not in _buffer_text(panel)

        # Group 1: the leading block's 9 rows (fad, pos, fn, b, fs, shad,
        # blur, bord, 3c). Group 2: one row for {\fs22}, labeled "Line 2".
        assert len(panel.tag_editor.get_rows()) == 9
        assert len(panel._tag_groups) == 1
        group = panel._tag_groups[0]
        assert group.header.get_title() == 'Line 2 tags'
        assert group.offset == len(USER_LINE_1) + 1
        rows = group.editor.get_rows()
        assert len(rows) == 1
        assert isinstance(rows[0], Adw.SpinRow)
        assert rows[0].get_title() == 'Size'
        assert panel.formatting_expander.get_subtitle() == '10 tags'

        # No-op load: byte-identical recomposition, nothing emitted.
        assert panel._compose_text() == USER_LINE
        ctx = GLib.MainContext.default()
        for _ in range(10):
            ctx.iteration(False)
        assert emitted == []

    def test_second_group_edit_keeps_block_on_its_line(self):
        panel = _make_panel()
        emitted = []
        panel.connect('text-changed', lambda w, p, t: emitted.append(t))
        panel.set_entry(_make_entry(USER_LINE), 0)

        row = panel._tag_groups[0].editor.get_rows()[0]
        row.set_value(48)
        _wait_debounce(panel)

        assert len(emitted) == 1
        # Full expected string: the leading block is untouched and the
        # edited {\fs48} stays at the start of the second line.
        assert emitted[0] == USER_LINE.replace('\\fs22}', '\\fs48}')
        assert panel._compose_text() == USER_LINE.replace('\\fs22}', '\\fs48}')

    def test_insert_before_block_offset_shifts_anchor(self):
        panel = _make_panel()
        panel.set_entry(_make_entry(USER_LINE), 0)

        buffer = panel.text_buffer
        buffer.insert(buffer.get_iter_at_offset(0), 'X')
        # The anchor moved past the insertion: the block still starts the
        # (now longer) second line, right after the newline.
        assert panel._tag_groups[0].offset == len(USER_LINE_1) + 2
        expected = USER_LEAD + 'X' + USER_LINE_1 + '\n{\\fs22}' + USER_LINE_2
        assert panel._compose_text() == expected
        _wait_debounce(panel)

    def test_deleting_newline_clamps_block_anchor(self):
        panel = _make_panel()
        panel.set_entry(_make_entry(USER_LINE), 0)

        buffer = panel.text_buffer
        newline = len(USER_LINE_1)
        buffer.delete(buffer.get_iter_at_offset(newline),
                      buffer.get_iter_at_offset(newline + 1))
        # The block survives (clamped to the deletion start) and the
        # recomposition stays well-formed with the lines merged.
        assert panel._tag_groups[0].offset == newline
        assert panel._compose_text() == USER_LINE.replace('\n', '')
        _wait_debounce(panel)

    def test_deleting_range_spanning_anchor_clamps_block(self):
        panel = _make_panel()
        panel.set_entry(_make_entry(USER_LINE), 0)

        buffer = panel.text_buffer
        start = len(USER_LINE_1) - 2
        buffer.delete(buffer.get_iter_at_offset(start),
                      buffer.get_iter_at_offset(start + 5))
        # The anchor clamps to the deletion start and the block survives.
        assert panel._tag_groups[0].offset == start
        expected = (USER_LEAD + USER_LINE_1[:-2]
                    + '{\\fs22}' + USER_LINE_2[2:])
        assert panel._compose_text() == expected
        _wait_debounce(panel)

    def test_mixed_blocks_all_become_groups(self):
        """Leading, mid-word and line-start blocks all get their own rows."""
        panel = _make_panel()
        emitted = []
        panel.connect('text-changed', lambda w, p, t: emitted.append(t))
        text = '{\\b1}before{\\i1}mid\n{\\u1}after'
        panel.set_entry(_make_entry(text), 0)

        assert _buffer_text(panel) == 'beforemid\nafter'
        assert len(panel._tag_groups) == 2
        assert [g.offset for g in panel._tag_groups] == [6, 10]
        assert panel._tag_groups[1].header.get_title() == 'Line 2 tags'
        assert panel._compose_text() == text
        ctx = GLib.MainContext.default()
        for _ in range(10):
            ctx.iteration(False)
        assert emitted == []

    def test_adjacent_line_start_blocks_get_separate_groups(self):
        panel = _make_panel()
        emitted = []
        panel.connect('text-changed', lambda w, p, t: emitted.append(t))
        panel.set_entry(_make_entry('a\n{\\b1}{\\i1}c'), 0)

        assert _buffer_text(panel) == 'a\nc'
        assert len(panel._tag_groups) == 2
        assert [g.header.get_title() for g in panel._tag_groups] == [
            'Line 2 tags', 'Line 2 tags']
        assert [g.editor.get_tag_count() for g in panel._tag_groups] == [1, 1]
        assert panel._compose_text() == 'a\n{\\b1}{\\i1}c'
        ctx = GLib.MainContext.default()
        for _ in range(10):
            ctx.iteration(False)
        assert emitted == []

    def test_removing_last_tag_of_second_group_drops_block(self):
        panel = _make_panel()
        emitted = []
        panel.connect('text-changed', lambda w, p, t: emitted.append(t))
        panel.set_entry(_make_entry(USER_LINE), 0)

        row = panel._tag_groups[0].editor.get_rows()[0]
        _find_trash_button(row).emit('clicked')
        _wait_debounce(panel)

        # The {} is gone entirely: the second line is clean.
        assert emitted and emitted[-1] == USER_LEAD + USER_LINE_1 + '\n' + USER_LINE_2
        # The emptied group is pruned outright so nothing can resurrect it.
        assert panel._tag_groups == []
        assert panel.formatting_expander.get_subtitle() == '9 tags'

    def test_switching_entries_does_not_emit(self):
        panel = _make_panel()
        emitted = []
        panel.connect('text-changed', lambda w, p, t: emitted.append(t))
        panel.set_entry(_make_entry(EXAMPLE_TEXT), 0)
        panel.set_entry(_make_entry('other'), 1)
        panel.set_entry(_make_entry(EXAMPLE_TEXT), 0)

        ctx = GLib.MainContext.default()
        for _ in range(10):
            ctx.iteration(False)
        assert emitted == []
        assert panel._compose_text() == EXAMPLE_TEXT

    # --- Per-line group expanders ---------------------------------------------

    def test_group_header_is_expander_with_snippet_and_add_button(self):
        """A line-start block gets a live, collapsible header of its own."""
        panel = _make_panel()
        panel.set_entry(_make_entry(USER_LINE), 0)

        group = panel._tag_groups[0]
        assert isinstance(group.header, Adw.ExpanderRow)
        assert group.header.get_expanded() is True
        assert group.header.get_title() == 'Line 2 tags'
        # The snippet is the clean text of the anchored line.
        assert group.header.get_subtitle() == USER_LINE_2
        # Its own add-tag button drives the group's editor.
        assert isinstance(group.add_button, Gtk.MenuButton)
        assert group.add_button.get_popover() is not None
        group.editor.add_tag('\\b1')
        assert panel._compose_text().endswith('\n{\\fs22\\b1}' + USER_LINE_2)

    def test_group_snippet_is_rest_of_line_and_truncates(self):
        panel = _make_panel()
        text = 'word\n{\\b1}second {\\i1}inline{\\i0} end'
        panel.set_entry(_make_entry(text), 0)

        # The snippet is what the block applies to: the clean text from its
        # position to the end of the line.
        group = panel._tag_groups[0]
        assert group.header.get_subtitle() == 'second inline end'

        long = 'a\n{\\b1}' + 'y' * 60
        panel.set_entry(_make_entry(long), 1)
        assert panel._tag_groups[0].header.get_subtitle() == 'y' * 40 + '…'

    def test_group_line_number_refreshes_on_text_edits(self):
        panel = _make_panel()
        panel.set_entry(_make_entry('one\ntwo\n{\\b1}three'), 0)

        assert panel._tag_groups[0].header.get_title() == 'Line 3 tags'

        buffer = panel.text_buffer
        buffer.insert(buffer.get_iter_at_offset(3), '\n')
        assert panel._tag_groups[0].header.get_title() == 'Line 4 tags'

        buffer.delete(buffer.get_iter_at_offset(3),
                      buffer.get_iter_at_offset(4))
        assert panel._tag_groups[0].header.get_title() == 'Line 3 tags'
        _wait_debounce(panel)

    # --- Adding formatting blocks (right-click flow) ---------------------------

    def test_add_tags_action_opens_dialog_at_click(self, monkeypatch):
        panel = _make_panel()
        panel.set_entry(_make_entry('plain text'), 0)
        opened = {}
        monkeypatch.setattr(
            panel, '_open_inline_tag_editor',
            lambda offset: opened.update(offset=offset))

        panel._inline_click_offset = 6  # after "plain "
        panel._on_inline_add_tags(None, None)

        assert opened == {'offset': 6}
        assert _buffer_text(panel) == 'plain text'  # buffer untouched

    def test_add_tags_action_uses_selection_start(self, monkeypatch):
        panel = _make_panel()
        panel.set_entry(_make_entry('keep moving forward'), 0)
        opened = {}
        monkeypatch.setattr(
            panel, '_open_inline_tag_editor',
            lambda offset: opened.update(offset=offset))

        buffer = panel.text_buffer
        buffer.select_range(buffer.get_iter_at_offset(5),
                            buffer.get_iter_at_offset(11))  # "moving"
        panel._inline_click_offset = 16  # click elsewhere: selection wins
        panel._on_inline_add_tags(None, None)

        assert opened == {'offset': 5}

    def test_added_tags_appear_in_list_immediately(self):
        """Adding formatting shows its rows right away, mid-line included."""
        from gsub.widgets.tag_editor import TagEditorRows

        panel = _make_panel()
        emitted = []
        panel.connect('text-changed', lambda w, p, t: emitted.append(t))
        panel.set_entry(_make_entry('keep moving forward'), 0)

        group = panel._inline_add_target(5)  # dialog opened before "moving"
        dialog_editor = TagEditorRows(Adw.PreferencesGroup())
        dialog_editor.add_tag('\\b1')
        panel._sync_inline_add(dialog_editor, group)

        # The group exists with its rows and a live snippet, before Done.
        assert [g.offset for g in panel._tag_groups] == [5]
        assert group.editor.get_block() == '{\\b1}'
        assert group.header.get_title() == 'Line 1 tags'
        assert group.header.get_subtitle() == 'moving forward'
        assert panel._compose_text() == 'keep {\\b1}moving forward'

        panel._finish_inline_add(dialog_editor, group)  # Done
        assert panel._tag_groups == [group]  # kept
        _wait_debounce(panel)
        assert emitted and emitted[-1] == 'keep {\\b1}moving forward'

    def test_added_tags_survive_debounce_and_close(self):
        """Tags added through the dialog are never lost around the close
        (regression: the old placeholder flow emitted a pending text
        without the block once the debounce had fired mid-dialog)."""
        from gsub.widgets.tag_editor import TagEditorRows

        panel = _make_panel()
        emitted = []
        panel.connect('text-changed', lambda w, p, t: emitted.append(t))
        entry = _make_entry('one\ntwo three')
        panel.set_entry(entry, 0)

        group = panel._inline_add_target(4)
        dialog_editor = TagEditorRows(Adw.PreferencesGroup())
        dialog_editor.add_tag('\\b1')
        panel._sync_inline_add(dialog_editor, group)
        _wait_debounce(panel)
        assert emitted == ['one\n{\\b1}two three']
        entry.text = emitted[-1]  # what the window's EditTextCommand wrote

        panel._finish_inline_add(dialog_editor, group)
        _wait_debounce(panel)
        assert emitted == ['one\n{\\b1}two three']
        assert entry.text == 'one\n{\\b1}two three'

    def test_add_at_line_start_creates_group(self):
        from gsub.widgets.tag_editor import TagEditorRows

        panel = _make_panel()
        panel.set_entry(_make_entry('one\ntwo three'), 0)

        group = panel._inline_add_target(4)
        dialog_editor = TagEditorRows(Adw.PreferencesGroup())
        dialog_editor.add_tag('\\b1')
        panel._sync_inline_add(dialog_editor, group)
        panel._finish_inline_add(dialog_editor, group)

        assert len(panel._tag_groups) == 1
        assert panel._tag_groups[0].offset == 4
        assert panel._tag_groups[0].editor.get_block() == '{\\b1}'
        assert panel._tag_groups[0].header.get_title() == 'Line 2 tags'
        assert panel._tag_groups[0].header.get_subtitle() == 'two three'
        _wait_debounce(panel)

    def test_add_at_zero_without_leading_targets_leading_rows(self):
        from gsub.widgets.tag_editor import TagEditorRows

        panel = _make_panel()
        panel.set_entry(_make_entry('hello world'), 0)

        assert panel._inline_add_target(0) is None
        dialog_editor = TagEditorRows(Adw.PreferencesGroup())
        dialog_editor.add_tag('\\b1')
        panel._sync_inline_add(dialog_editor, None)
        panel._finish_inline_add(dialog_editor, None)

        assert panel._tag_groups == []
        assert panel.tag_editor.get_block() == '{\\b1}'
        assert panel._compose_text() == '{\\b1}hello world'
        _wait_debounce(panel)

    def test_add_at_zero_with_leading_creates_group(self):
        from gsub.widgets.tag_editor import TagEditorRows

        panel = _make_panel()
        panel.set_entry(_make_entry('{\\i1}hello'), 0)

        group = panel._inline_add_target(0)
        assert group is not None
        dialog_editor = TagEditorRows(Adw.PreferencesGroup())
        dialog_editor.add_tag('\\b1')
        panel._sync_inline_add(dialog_editor, group)
        panel._finish_inline_add(dialog_editor, group)

        assert panel.tag_editor.get_block() == '{\\i1}'
        assert panel._compose_text() == '{\\i1}{\\b1}hello'
        _wait_debounce(panel)

    def test_closing_without_tags_prunes_group_and_emits_nothing(self):
        from gsub.widgets.tag_editor import TagEditorRows

        panel = _make_panel()
        emitted = []
        panel.connect('text-changed', lambda w, p, t: emitted.append(t))
        panel.set_entry(_make_entry('keep moving forward'), 0)

        group = panel._inline_add_target(5)
        dialog_editor = TagEditorRows(Adw.PreferencesGroup())
        # Even an add-then-remove-all cycle in the dialog ends clean.
        dialog_editor.add_tag('\\b1')
        panel._sync_inline_add(dialog_editor, group)
        _find_trash_button(dialog_editor.get_rows()[0]).emit('clicked')
        panel._sync_inline_add(dialog_editor, group)

        panel._finish_inline_add(dialog_editor, group)

        assert panel._tag_groups == []
        assert group.header.get_parent() is None
        assert panel._compose_text() == 'keep moving forward'
        _wait_debounce(panel)
        assert emitted == []

    def test_added_group_orders_with_existing_groups(self):
        from gsub.widgets.tag_editor import TagEditorRows

        panel = _make_panel()
        panel.set_entry(_make_entry(USER_LINE), 0)

        group = panel._inline_add_target(0)
        dialog_editor = TagEditorRows(Adw.PreferencesGroup())
        dialog_editor.add_tag('\\u1')
        panel._sync_inline_add(dialog_editor, group)
        panel._finish_inline_add(dialog_editor, group)

        offsets = [g.offset for g in panel._tag_groups]
        assert offsets == sorted(offsets) == [0, len(USER_LINE_1) + 1]
        # Headers appear in the same order as their offsets.
        indexes = [g.header.get_index() for g in panel._tag_groups]
        assert indexes == sorted(indexes)
        expected = (USER_LEAD + '{\\u1}' + USER_LINE_1
                    + '\n{\\fs22}' + USER_LINE_2)
        assert panel._compose_text() == expected
        _wait_debounce(panel)

    def test_inline_menu_content(self):
        from gi.repository import GLib

        panel = _make_panel()

        # ASS: the extra menu appends Add Formatting Here to the text
        # view's built-in context menu (Copy/Cut/Paste come from GTK
        # itself — a custom Copy action here called
        # TextBuffer.copy_clipboard() without its clipboard argument).
        menu = panel.text_view.get_extra_menu()
        assert menu.get_n_items() == 1
        variant = menu.get_item_attribute_value(0, 'action', GLib.VariantType('s'))
        assert variant.get_string() == 'text-tags.add'

        srt_panel = _make_panel(fmt=SubtitleFormat.SRT)
        assert srt_panel.text_view.get_extra_menu().get_n_items() == 0

    def test_inline_add_action_targets_selection_or_click(self, monkeypatch):
        panel = _make_panel()
        panel.set_entry(_make_entry('hello world'), 0)
        calls = []
        monkeypatch.setattr(panel, '_open_inline_tag_editor',
                            lambda offset: calls.append(offset))

        # With a selection, formatting is added at its start.
        buffer = panel.text_buffer
        buffer.select_range(buffer.get_iter_at_offset(6),
                            buffer.get_iter_at_offset(11))
        panel.text_view.activate_action('text-tags.add', None)
        assert calls == [6]

        # Without one, the recorded right-click position is used.
        buffer.select_range(buffer.get_iter_at_offset(0),
                            buffer.get_iter_at_offset(0))
        panel._inline_click_offset = 3
        panel.text_view.activate_action('text-tags.add', None)
        assert calls == [6, 3]

    def test_added_leading_row_stays_before_group_headers(self):
        panel = _make_panel()
        panel.set_entry(_make_entry('{\\b1}lead line\n{\\i1}second line'), 0)

        group_header = panel._tag_groups[0].header
        lead_rows = panel.tag_editor.get_rows()
        assert lead_rows[0].get_index() < group_header.get_index()

        panel.tag_editor.add_tag('\\fs40')
        lead_rows = panel.tag_editor.get_rows()
        assert max(r.get_index() for r in lead_rows) < group_header.get_index()

    def test_removing_last_tag_prunes_group_so_it_cannot_resurrect(self):
        panel = _make_panel()
        panel.set_entry(_make_entry(USER_LINE), 0)
        header = panel._tag_groups[0].header

        row = panel._tag_groups[0].editor.get_rows()[0]
        _find_trash_button(row).emit('clicked')

        assert panel._tag_groups == []
        # Reordering (triggered by adding a leading-block tag) must not
        # reattach the removed header.
        panel.tag_editor.add_tag('\\b1')
        assert panel._tag_groups == []
        assert header.get_parent() is None

    def test_pos_row_edit_keeps_untouched_coordinate(self):
        """An out-of-range coordinate is displayed clamped but survives an
        edit of the other spin; only the touched coordinate is rewritten."""
        from gsub.widgets.tag_editor import TagEditorRows

        editor = TagEditorRows(Adw.PreferencesGroup())
        editor.load_body('\\pos(5000,50)')
        x_spin, y_spin = _find_spinbuttons(editor.get_rows()[0])
        assert x_spin.get_value() == 4096  # display is clamped...

        y_spin.set_value(75)
        assert editor.get_block() == '{\\pos(5000,75)}'  # ...the tag is not

        x_spin.set_value(100)  # touching X commits its (spin) value
        assert editor.get_block() == '{\\pos(100,75)}'

    def test_v9_structured_tag_rows_and_validation(self):
        from gsub.widgets.tag_editor import ADDABLE_TAGS, TagEditorRows
        from gsub.widgets.style_widgets import AlignmentGrid

        names = {item[0] for item in ADDABLE_TAGS}
        assert {'alignment', 'alpha', 'scale-x', 'rot-z', 'fade', 'move', 'custom'} <= names

        editor = TagEditorRows(Adw.PreferencesGroup())
        editor.load_body('\\an5\\alpha&H40&\\fscx120\\frz45\\fad(100,200)\\move(1,2,3,4)')
        rows = editor.get_rows()
        assert len(rows) == 6
        # \an uses AlignmentGrid suffix, \alpha and \fscx/\frz use Adw.SpinRow
        assert isinstance(rows[1], Adw.SpinRow)
        assert isinstance(rows[2], Adw.SpinRow)
        assert isinstance(rows[3], Adw.SpinRow)
        assert rows[0].get_title() == 'Alignment'
        assert isinstance(rows[0].get_first_child(), object)
        # Find AlignmentGrid inside row 0
        def _has_grid(w):
            if isinstance(w, AlignmentGrid):
                return True
            c = w.get_first_child()
            while c is not None:
                if _has_grid(c):
                    return True
                c = c.get_next_sibling()
            return False

        assert _has_grid(rows[0])

        # Raw row shows 'error' CSS class when invalid, clears when valid
        editor.load_body('\\t(\\fs20,\\fs30,1)')
        raw_row = editor.get_rows()[0]
        raw_row.set_text('\\t(\\fs20')
        assert raw_row.has_css_class('error')
        raw_row.set_text('\\t(\\fs20,\\fs30,1)')
        assert not raw_row.has_css_class('error')

        # Custom tag appends an editable raw row starting in error state until completed
        editor.add_custom_tag()
        custom_row = editor.get_rows()[-1]
        assert isinstance(custom_row, Adw.EntryRow)
        assert custom_row.has_css_class('error')
        custom_row.set_text('\\be1')
        assert not custom_row.has_css_class('error')
        assert '\\be1' in editor.get_block()

    def test_incomplete_custom_tag_never_corrupts_block_or_finish_inline_add(self):
        from gsub.widgets.tag_editor import TagEditorRows

        # Empty editor + uncommitted custom tag -> get_block() is None (never "{\}").
        editor = TagEditorRows(Adw.PreferencesGroup())
        editor.add_custom_tag()
        assert editor.get_block() is None
        assert editor.get_rows()[0].get_text() == '\\'
        assert editor.get_rows()[0].has_css_class('error')

        # Existing tag + uncommitted custom tag -> never "{\b1\}".
        editor.load_body('\\b1')
        editor.add_custom_tag()
        assert editor.get_block() == '{\\b1}'

        # Closing Add Formatting dialog with only an incomplete custom tag drops the group.
        panel = _make_panel()
        emitted = []
        panel.connect('text-changed', lambda w, p, t: emitted.append(t))
        panel.set_entry(_make_entry('hello world'), 0)

        group = panel._inline_add_target(6)
        dialog_editor = TagEditorRows(Adw.PreferencesGroup())
        dialog_editor.add_custom_tag()
        panel._finish_inline_add(dialog_editor, group)
        assert panel._tag_groups == []
        assert panel._compose_text() == 'hello world'
        _wait_debounce(panel)
        assert emitted == []

    def test_leading_custom_tag_row_stays_before_per_line_group_headers(self):
        panel = _make_panel()
        panel.set_entry(_make_entry('{\\b1}lead line\n{\\i1}second line'), 0)

        group_header = panel._tag_groups[0].header
        panel.tag_editor.add_custom_tag()
        lead_rows = panel.tag_editor.get_rows()
        assert len(lead_rows) == 2
        assert max(r.get_index() for r in lead_rows) < group_header.get_index()
        # Uncommitted custom tag does not corrupt recomposed text.
        assert panel._compose_text() == '{\\b1}lead line\n{\\i1}second line'

    def test_inline_color_row_uses_24bit_bbggrr_without_alpha(self):
        from gsub.widgets.tag_editor import ADDABLE_TAGS, TagEditorRows

        # Default color tags in ADDABLE_TAGS are 24-bit &HBBGGRR&.
        color_defaults = {
            name: raw for name, _label, raw in ADDABLE_TAGS
            if name.endswith('-color')
        }
        assert color_defaults['primary-color'] == '\\c&HFFFFFF&'
        assert color_defaults['secondary-color'] == '\\2c&H0000FF&'
        assert color_defaults['outline-color'] == '\\3c&H000000&'
        assert color_defaults['shadow-color'] == '\\4c&H000000&'

        editor = TagEditorRows(Adw.PreferencesGroup())
        editor.load_body('\\c&HFFFFFF&')
        row = editor.get_rows()[0]

        def _find_color_button(widget):
            if isinstance(widget, Gtk.ColorDialogButton):
                return widget
            child = widget.get_first_child()
            while child is not None:
                found = _find_color_button(child)
                if found is not None:
                    return found
                child = child.get_next_sibling()
            return None

        btn = _find_color_button(row)
        assert btn is not None
        assert btn.get_dialog().get_with_alpha() is False

        # Setting a semi-transparent RGBA still emits 24-bit &HBBGGRR&.
        btn.set_rgba(Gdk.RGBA(1.0, 0.0, 0.5, 0.25))
        assert editor.get_block() == '{\\c&H8000FF&}'

    def test_multi_spin_rows_layout_width_editing_and_removal(self):
        from gsub.widgets.tag_editor import TagEditorRows

        win = Gtk.Window()
        group = Adw.PreferencesGroup()
        win.set_child(group)
        editor = TagEditorRows(group)

        changed_count = 0
        def on_changed(_ed):
            nonlocal changed_count
            changed_count += 1
        editor.connect('changed', on_changed)

        editor.load_body('\\move(10,20,300,400,500,1500)\\pos(5000,50)\\fad(150,250)')
        move_row, pos_row, fad_row = editor.get_rows()

        for row, expected_title, expected_spins, expected_wc in (
            (move_row, 'Move', 4, 4),
            (pos_row, 'Position', 2, 4),
            (fad_row, 'Fade', 2, 5),
        ):
            assert isinstance(row, Adw.PreferencesRow)
            assert not isinstance(row, Adw.ActionRow)
            assert row.get_activatable() is False
            assert row.get_title() == expected_title
            min_w, _nat_w, _, _ = row.measure(Gtk.Orientation.HORIZONTAL, -1)
            assert min_w <= 340, f"{expected_title} row min width {min_w} > 340"
            spins = _find_spinbuttons(row)
            assert len(spins) == expected_spins
            for spin in spins:
                assert spin.get_hexpand() is True
                assert spin.get_width_chars() == expected_wc

        # Editing Move preserves optional trailing t1, t2 args verbatim.
        move_spins = _find_spinbuttons(move_row)
        assert [int(s.get_value()) for s in move_spins] == [10, 20, 300, 400]
        move_spins[2].set_value(350)
        assert '\\move(10,20,350,400,500,1500)' in editor.get_block()

        # Editing Pos Y preserves clamped/untouched X verbatim.
        pos_spins = _find_spinbuttons(pos_row)
        assert pos_spins[0].get_value() == 4096
        pos_spins[1].set_value(75)
        assert '\\pos(5000,75)' in editor.get_block()

        # Editing Fade updates In and Out cleanly.
        fad_spins = _find_spinbuttons(fad_row)
        fad_spins[0].set_value(300)
        fad_spins[1].set_value(400)
        assert '\\fad(300,400)' in editor.get_block()

        # Removing each row via trash button updates the block and emits changed.
        before = changed_count
        _find_trash_button(move_row).emit('clicked')
        assert '\\move(' not in editor.get_block()
        assert changed_count == before + 1

        _find_trash_button(pos_row).emit('clicked')
        assert editor.get_block() == '{\\fad(300,400)}'

        _find_trash_button(fad_row).emit('clicked')
        assert editor.get_block() is None
        win.destroy()

    def test_alignment_row_grid_vertical_margins(self):
        from gsub.widgets.style_widgets import AlignmentGrid
        from gsub.widgets.tag_editor import TagEditorRows

        editor = TagEditorRows(Adw.PreferencesGroup())
        editor.load_body('\\an5')
        row = editor.get_rows()[0]

        def _find_grid(widget):
            if isinstance(widget, AlignmentGrid):
                return widget
            child = widget.get_first_child()
            while child is not None:
                found = _find_grid(child)
                if found is not None:
                    return found
                child = child.get_next_sibling()
            return None

        grid = _find_grid(row)
        assert grid is not None
        assert grid.get_margin_top() == 6
        assert grid.get_margin_bottom() == 6

    def test_argless_reset_tags_render_clean_reset_rows(self):
        from gsub.widgets.tag_editor import TagEditorRows

        def _collect_widgets(widget, cls):
            found = []
            if isinstance(widget, cls):
                found.append(widget)
            child = widget.get_first_child()
            while child is not None:
                found.extend(_collect_widgets(child, cls))
                child = child.get_next_sibling()
            return found

        expected = [
            ('\\c', 'Reset Colour', '\\c'),
            ('\\1c', 'Reset Primary (1c)', '\\1c'),
            ('\\2c', 'Reset Secondary (2c)', '\\2c'),
            ('\\3c', 'Reset Outline (3c)', '\\3c'),
            ('\\4c', 'Reset Shadow (4c)', '\\4c'),
            ('\\fn', 'Reset Font', '\\fn'),
            ('\\fs', 'Reset Size', '\\fs'),
            ('\\fsp', 'Reset Letter Spacing', '\\fsp'),
            ('\\bord', 'Reset Border Width', '\\bord'),
            ('\\shad', 'Reset Shadow Depth', '\\shad'),
            ('\\alpha', 'Reset Alpha', '\\alpha'),
            ('\\1a', 'Reset Primary Alpha (1a)', '\\1a'),
            ('\\2a', 'Reset Secondary Alpha (2a)', '\\2a'),
            ('\\3a', 'Reset Outline Alpha (3a)', '\\3a'),
            ('\\4a', 'Reset Shadow Alpha (4a)', '\\4a'),
            ('\\fscx', 'Reset Scale X', '\\fscx'),
            ('\\fscy', 'Reset Scale Y', '\\fscy'),
            ('\\frz', 'Reset Rotation Z', '\\frz'),
            ('\\frx', 'Reset Rotation X', '\\frx'),
            ('\\fry', 'Reset Rotation Y', '\\fry'),
            ('\\blur', 'Reset Blur', '\\blur'),
        ]
        body = ''.join(raw for raw, _, _ in expected)
        editor = TagEditorRows(Adw.PreferencesGroup())
        editor.load_body(body)

        rows = editor.get_rows()
        assert len(rows) == len(expected)
        # Untouched reset tags round-trip byte-for-byte.
        assert editor.get_block() == '{' + body + '}'

        for row, (_raw, exp_title, exp_sub) in zip(rows, expected):
            assert isinstance(row, Adw.ActionRow)
            assert not isinstance(row, (Adw.SpinRow, Adw.ComboRow))
            assert _collect_widgets(row, Gtk.ColorDialogButton) == []
            assert row.get_title() == exp_title
            assert row.get_subtitle() == exp_sub
            labels = [lbl.get_label() for lbl in _collect_widgets(row, Gtk.Label)]
            assert 'Style default' in labels
            assert _find_trash_button(row) is not None

        # Whitespace-only or empty-paren forms also render as reset rows.
        editor.load_body('\\c()\\fn \\fs()')
        ws_rows = editor.get_rows()
        assert [r.get_title() for r in ws_rows] == [
            'Reset Colour', 'Reset Font', 'Reset Size'
        ]
        assert editor.get_block() == '{\\c()\\fn \\fs()}'

        # Removing a reset row via trash button drops it and emits changed.
        emitted = []
        editor.connect('changed', lambda _ed: emitted.append(editor.get_block()))
        _find_trash_button(ws_rows[0]).emit('clicked')
        assert emitted == ['{\\fn \\fs()}']

        # Explicit-argument tags still build their normal interactive rows.
        editor.load_body('\\c&H0000FF&\\fs24\\fsp0\\fnArial\\alpha&H80&')
        normal_rows = editor.get_rows()
        assert len(_collect_widgets(normal_rows[0], Gtk.ColorDialogButton)) == 1
        assert isinstance(normal_rows[1], Adw.SpinRow)
        assert normal_rows[1].get_value() == 24
        assert isinstance(normal_rows[2], Adw.SpinRow)
        assert normal_rows[2].get_value() == 0
        assert isinstance(normal_rows[3], Adw.ComboRow)
        assert isinstance(normal_rows[4], Adw.SpinRow)
        assert normal_rows[4].get_value() == 128


class TestSubtitleListCleanDisplay:
    def _make_view(self, texts):
        from gsub.widgets.subtitle_list import SubtitleListView

        doc = SubtitleDocument(format=SubtitleFormat.ASS)
        doc.entries = [_make_entry(t, i + 1) for i, t in enumerate(texts)]
        doc.reindex()

        window = Gtk.Window()
        view = SubtitleListView()
        window.set_child(view)
        view.set_document(doc)
        return view

    def test_row_title_is_clean_text(self):
        view = self._make_view([EXAMPLE_TEXT])
        item = view.list_store.get_item(0)

        assert item.entry_text == 'الحلقة 13'
        # The raw text stays on the entry model untouched.
        assert item._text == EXAMPLE_TEXT
        assert view.document.entries[0].text == EXAMPLE_TEXT

    def test_search_matches_clean_text_only(self):
        view = self._make_view([EXAMPLE_TEXT, 'Georgia peaches'])

        view.search_entry.set_text('الحلقة')
        assert view._search_matches == [0]

        view.search_entry.set_text('Georgia')
        assert view._search_matches == [1]

    def test_search_matches_midline_text(self):
        view = self._make_view(['{\b1}hello world{\b0}'])
        view.search_entry.set_text('hello')
        assert view._search_matches == [0]

    def test_long_clean_text_truncated(self):
        view = self._make_view(['{\\b1}' + 'x' * 200])
        item = view.list_store.get_item(0)
        assert item.entry_text == 'x' * 120
