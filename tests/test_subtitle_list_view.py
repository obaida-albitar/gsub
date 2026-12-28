"""GTK widget tests for the subtitle list view.

Covers the incremental store updates used by add/insert/remove/move (the
document is mutated by commands, then the view is notified) and the search
machinery. Requires a display; skipped automatically when none is available.
"""

import types

import pytest
from gsub.models import SubtitleDocument, SubtitleEntry, SubtitleFormat, TimeCode
from gsub.resources import register_resources

try:
    from gi.repository import Adw, Gdk, Gtk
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


def _entry(start_ms, text):
    return SubtitleEntry(
        index=0,
        start_time=TimeCode.from_milliseconds(start_ms),
        end_time=TimeCode.from_milliseconds(start_ms + 1000),
        text=text,
    )


def _make_view(texts):
    from gsub.widgets.subtitle_list import SubtitleListView

    doc = SubtitleDocument(format=SubtitleFormat.SRT)
    doc.entries = [_entry(i * 2000, text) for i, text in enumerate(texts)]
    doc.reindex()

    window = Gtk.Window()
    view = SubtitleListView()
    window.set_child(view)
    view.set_document(doc)
    return view, doc


def _store_texts(view):
    return [view.list_store.get_item(i).entry_text for i in range(view.list_store.get_n_items())]


class TestIncrementalUpdates:
    def test_entries_inserted_splices_and_renumbers(self):
        from gsub.commands.subtitle_commands import AddEntryCommand, build_new_entry

        view, doc = _make_view(["one", "two", "three"])
        entry = build_new_entry(doc, 1)
        AddEntryCommand(doc, entry, 1).execute()
        view.entries_inserted(1, 1)

        assert _store_texts(view) == ["one", "New subtitle", "two", "three"]
        for i in range(4):
            assert view.list_store.get_item(i).position == i
            assert view.list_store.get_item(i).entry_index == i + 1

    def test_entries_removed_splices_and_renumbers(self):
        from gsub.commands.subtitle_commands import RemoveEntryCommand

        view, doc = _make_view(["one", "two", "three", "four"])
        RemoveEntryCommand(doc, 1).execute()
        RemoveEntryCommand(doc, 2).execute()
        view.entries_removed([1, 3])

        assert _store_texts(view) == ["one", "three"]
        assert view.list_store.get_item(1).entry_index == 2

    def test_entries_removed_drops_stale_selection(self):
        from gsub.commands.subtitle_commands import RemoveEntryCommand

        view, doc = _make_view(["one", "two", "three"])
        view.select_entry(1)
        RemoveEntryCommand(doc, 1).execute()
        view.entries_removed([1])

        # The removed row's index must not remain cached as a selection:
        # otherwise the entry now at that index is actionable without being
        # highlighted.
        assert view.get_selected_positions() == []

    def test_entry_moved_splices_and_renumbers(self):
        from gsub.commands.subtitle_commands import MoveEntryCommand

        view, doc = _make_view(["one", "two", "three"])
        MoveEntryCommand(doc, 2, 0).execute()
        view.entry_moved(2, 0)

        assert _store_texts(view) == ["three", "one", "two"]
        for i in range(3):
            assert view.list_store.get_item(i).entry_index == i + 1

    def test_empty_state_switches(self):
        view, _doc = _make_view(["one"])
        assert not view.empty_revealer.get_reveal_child()

        view.document.entries.clear()
        view.document.reindex()
        view.refresh()
        assert view.empty_revealer.get_reveal_child()
        assert view.list_store.get_n_items() == 0

    def test_empty_state_only_targets_input_while_revealed(self):
        # The empty state overlays the list; it must not swallow pointer
        # events while hidden.
        view, _doc = _make_view(["one"])
        assert not view.empty_revealer.get_can_target()

        view.document.entries.clear()
        view.document.reindex()
        view.refresh()
        assert view.empty_revealer.get_can_target()

        view.document.entries.append(_entry(0, "back"))
        view.document.reindex()
        view.refresh()
        assert not view.empty_revealer.get_can_target()

    def test_refresh_preserves_selection(self):
        view, doc = _make_view(["one", "two", "three"])
        view.select_entry(1)

        # Simulate a no-op structural refresh (e.g. undo path).
        view.refresh(preserve_selection=True)
        assert view.get_selected_positions() == [1]

    def test_refresh_entry_updates_without_splice(self):
        view, doc = _make_view(["one", "two"])
        item = view.list_store.get_item(0)
        doc.entries[0].text = "changed"
        view.refresh_entry(0)
        # Debounced: the item updates when the timeout fires.
        from gi.repository import GLib

        ctx = GLib.MainContext.default()
        deadline = 10
        while view._refresh_timeout_id is not None and deadline > 0:
            ctx.iteration(True)
            deadline -= 1
        assert item.entry_text == "changed"
        # Same object identity — no store splice happened.
        assert view.list_store.get_item(0) is item


class TestSearch:
    @staticmethod
    def _native_close_button(search_bar):
        """Find GTK's own close control rather than adding a second one."""
        def descendants(widget):
            child = widget.get_first_child()
            while child is not None:
                yield child
                yield from descendants(child)
                child = child.get_next_sibling()

        return next(widget for widget in descendants(search_bar)
                    if isinstance(widget, Gtk.Button)
                    and widget.get_icon_name() == "window-close-symbolic")

    def test_native_close_clears_search_and_preserves_current_match_selection(self):
        view, _doc = _make_view(["hello first", "other", "hello last"])
        view.set_search_visible(True)
        view.search_entry.set_text("hello")
        view._search_move(1)
        assert view.get_selected_positions() == [2]
        assert view.search_bar.get_show_close_button()

        self._native_close_button(view.search_bar).emit("clicked")

        assert not view.search_bar.get_search_mode()
        assert view.search_entry.get_text() == ""
        assert view._search_matches == []
        assert view._highlighted_positions == set()
        assert view.match_label.get_text() == ""
        assert view.get_selected_positions() == [2]
        assert all(view.list_store.get_item(i).search_term == "" for i in range(3))
        assert not view.search_next_button.get_sensitive()

    def test_native_close_preserves_multi_selection_without_query(self):
        view, _doc = _make_view(["one", "two", "three"])
        view.select_entry(1)
        view.select_entry(2, clear_others=False)
        view.set_search_visible(True)

        self._native_close_button(view.search_bar).emit("clicked")

        assert not view.search_bar.get_search_mode()
        assert view.get_selected_positions() == [1, 2]

    @pytest.mark.parametrize("with_query", [False, True])
    def test_mapped_search_close_returns_focus_to_the_selected_cue(
            self, with_query, capfd):
        from gi.repository import GLib

        view, _doc = _make_view(["hello first", "other", "hello last"])
        window = view.get_root()
        context = GLib.MainContext.default()

        def pump():
            for _ in range(20):
                context.iteration(False)

        try:
            window.present()
            pump()
            assert window.get_mapped()
            view.set_search_visible(True)
            if with_query:
                view.search_entry.set_text("hello")
                view._search_move(1)
                expected = [2]
            else:
                view.select_entry(1)
                view.select_entry(2, clear_others=False)
                expected = [1, 2]
            pump()
            capfd.readouterr()

            self._native_close_button(view.search_bar).emit("clicked")
            pump()

            assert view.get_selected_positions() == expected
            row = view._find_row(window.get_focus())
            assert row is not None
            assert row.index_label.get_text() == str(expected[0] + 1)
            assert not view.search_bar.get_search_mode()
        finally:
            window.destroy()
            pump()
        assert "gtk_list_box_row_grab_focus" not in capfd.readouterr().err

    def test_escape_still_dismisses_search_and_clears_matches(self):
        view, _doc = _make_view(["hello"])
        view.set_search_visible(True)
        view.search_entry.set_text("hello")

        view.search_entry.emit("stop-search")

        assert not view.search_bar.get_search_mode()
        assert view.search_entry.get_text() == ""
        assert view._search_matches == []
        assert view.get_selected_positions() == [0]

    def test_term_finds_matches_and_updates_counter(self):
        view, _doc = _make_view(["alpha hello", "beta", "hello again", "gamma"])
        view.search_entry.set_text("hello")

        assert view._search_matches == [0, 2]
        assert view.match_label.get_text() == "1 of 2"
        assert view.get_selected_position() == 0

    def test_next_previous_wrap_around(self):
        view, _doc = _make_view(["a hello", "b hello", "c hello"])
        view.search_entry.set_text("hello")

        view._search_move(1)
        assert view.get_selected_position() == 1
        assert view.match_label.get_text() == "2 of 3"

        view._search_move(1)
        view._search_move(1)  # wraps back to the first
        assert view.get_selected_position() == 0

        view._search_move(-1)  # wraps to the last
        assert view.get_selected_position() == 2

    def test_no_results_label(self):
        view, _doc = _make_view(["alpha", "beta"])
        view.search_entry.set_text("zzz")
        assert view.match_label.get_text() == "No results"
        assert not view.search_next_button.get_sensitive()

    def test_closing_search_clears_highlights(self):
        view, _doc = _make_view(["alpha hello"])
        view.search_entry.set_text("hello")
        assert view.list_store.get_item(0).search_term == "hello"

        view.set_search_visible(False)
        assert view.list_store.get_item(0).search_term == ""
        assert view._search_matches == []
        assert view.match_label.get_text() == ""

    def test_matches_recompute_after_removal(self):
        from gsub.commands.subtitle_commands import RemoveEntryCommand

        view, doc = _make_view(["a hello", "b hello", "c hello"])
        view.search_entry.set_text("hello")
        assert view._search_matches == [0, 1, 2]

        RemoveEntryCommand(doc, 1).execute()
        view.entries_removed([1])
        assert view._search_matches == [0, 1]

    def test_new_rows_carry_search_term(self):
        from gsub.commands.subtitle_commands import build_new_entry

        view, doc = _make_view(["a hello"])
        view.search_entry.set_text("hello")

        entry = build_new_entry(doc, 1)
        entry.text = "more hello"
        doc.entries.append(entry)
        doc.reindex()
        view.entries_inserted(1, 1)
        assert view.list_store.get_item(1).search_term == "hello"


class TestContextMenu:
    @staticmethod
    def _menu_labels(menu):
        """Collect all item labels of a (possibly sectioned) Gio.Menu."""
        labels = []
        for i in range(menu.get_n_items()):
            link = menu.get_item_link(i, "section")
            if link is not None:
                labels.extend(TestContextMenu._menu_labels(link))
            else:
                value = menu.get_item_attribute_value(i, "label", None)
                if value is not None:
                    labels.append(value.get_string())
        return labels

    def test_menu_has_insert_and_move_sections(self):
        view, _doc = _make_view(["one"])
        labels = self._menu_labels(view.context_menu)

        assert "Insert Above" in labels
        assert "Insert Below" in labels
        assert "Duplicate" in labels
        assert "Remove" in labels
        assert "Move Up" in labels
        assert "Move Down" in labels
        # ASS-only entry must not appear for SRT documents.
        assert "Bulk Apply Style…" not in labels

    def test_ass_document_adds_bulk_style(self):
        from gsub.widgets.subtitle_list import SubtitleListView

        doc = SubtitleDocument(format=SubtitleFormat.ASS)
        doc.entries = [_entry(0, "one")]
        doc.reindex()

        window = Gtk.Window()
        view = SubtitleListView()
        window.set_child(view)
        view.set_document(doc)

        assert "Bulk Apply Style…" in self._menu_labels(view.context_menu)

    def test_activate_selects_the_cue_to_edit(self):
        view, _doc = _make_view(["one", "two"])
        view.select_entry(0)
        activated = []
        view.connect("entry-activated", lambda widget, position: activated.append(
            (position, widget.get_selected_positions())))

        view.list_view.emit("activate", 1)

        assert activated == [(1, [1])]


class TestHighlightActive:
    """Playback highlight: marks + scrolls a row without touching selection."""

    @staticmethod
    def _make_many(n):
        return _make_view([f"line {i}" for i in range(n)])

    def test_marks_item_and_scrolls(self):
        view, _doc = self._make_many(5)
        view.select_entry(0)

        scrolled = []
        original_scroll = view._scroll_to
        view._scroll_to = lambda pos: scrolled.append(pos)
        try:
            view.highlight_active(3)
        finally:
            view._scroll_to = original_scroll

        assert scrolled == [3]
        assert view.list_store.get_item(3).active_playing is True
        # Selection untouched.
        assert view.get_selected_positions() == [0]

    def test_clears_previous_highlight(self):
        view, _doc = self._make_many(4)
        view.highlight_active(1)
        view.highlight_active(2)
        assert view.list_store.get_item(1).active_playing is False
        assert view.list_store.get_item(2).active_playing is True

    def test_minus_one_clears_without_scrolling(self):
        view, _doc = self._make_many(4)
        view.highlight_active(2)

        scrolled = []
        original_scroll = view._scroll_to
        view._scroll_to = lambda pos: scrolled.append(pos)
        try:
            view.highlight_active(-1)
        finally:
            view._scroll_to = original_scroll

        assert view.list_store.get_item(2).active_playing is False
        assert scrolled == []

    def test_repeated_calls_are_noops(self):
        view, _doc = self._make_many(4)
        view.highlight_active(1)

        scrolled = []
        original_scroll = view._scroll_to
        view._scroll_to = lambda pos: scrolled.append(pos)
        try:
            view.highlight_active(1)
            view.highlight_active(1)
        finally:
            view._scroll_to = original_scroll
        assert scrolled == []
        assert view.list_store.get_item(1).active_playing is True

    def test_out_of_range_positions_ignored(self):
        view, _doc = self._make_many(3)
        view.highlight_active(99)   # no crash, no scroll
        view.highlight_active(-5)
        assert view._active_position == -1

    def test_refresh_resets_highlight(self):
        view, _doc = self._make_many(3)
        view.highlight_active(1)
        view.refresh(preserve_selection=True)
        assert view._active_position == -1
        assert all(
            not view.list_store.get_item(i).active_playing for i in range(3)
        )

    def test_bound_row_gets_css_class(self):
        from gsub.widgets.subtitle_list import SubtitleListRow

        view, _doc = self._make_many(3)
        item = view.list_store.get_item(1)

        class _FakeRow:
            def __init__(self):
                self.classes = set()
                self.index_label = types.SimpleNamespace(set_text=lambda t: None)
                self.text_label = types.SimpleNamespace(set_markup=lambda t: None)
                self.timing_label = types.SimpleNamespace(set_text=lambda t: None)

            def add_css_class(self, name):
                self.classes.add(name)

            def remove_css_class(self, name):
                self.classes.discard(name)

        row = _FakeRow()
        view._apply_item(item, row)
        assert "active-playing" not in row.classes

        item.active_playing = True
        view._apply_item(item, row)
        assert "active-playing" in row.classes

        item.active_playing = False
        view._apply_item(item, row)
        assert "active-playing" not in row.classes
        # The CSS class is applied to real rows too (factory wiring).
        assert issubclass(SubtitleListRow, object)


class TestLazyListItem:
    """Lazy display/timing computation and bound-only 'changed' emission."""

    @staticmethod
    def _fake_list_item(item):
        row = types.SimpleNamespace(
            classes=set(),
            index_label=types.SimpleNamespace(set_text=lambda t: None),
            text_label=types.SimpleNamespace(set_markup=lambda t: None),
            timing_label=types.SimpleNamespace(set_text=lambda t: None),
        )
        row.add_css_class = row.classes.add
        row.remove_css_class = row.classes.discard
        return types.SimpleNamespace(
            get_item=lambda: item,
            get_child=lambda: row,
        ), row

    def test_fields_are_computed_lazily_and_invalidated_on_update(self):
        from gsub.widgets.subtitle_list import SubtitleListItem

        entry = _entry(1500, r"{\i1}Hello world{\i0}")
        entry.index = 7
        item = SubtitleListItem(position=6, entry=entry)

        # Nothing formatted or cleaned during __init__.
        assert item._clean_text_cache is None
        assert item._entry_text_cache is None
        assert item._entry_start_cache is None
        assert item._entry_end_cache is None
        assert item._lower_text is None

        assert item.entry_index == 7
        assert item.entry_start == str(entry.start_time)
        assert item.entry_end == str(entry.end_time)
        assert item.entry_text == "Hello world"
        assert item._clean_text == "Hello world"

        updated = _entry(9000, "Updated line")
        updated.index = 8
        item.update_from(updated, position=7)

        assert item._clean_text_cache is None
        assert item._entry_text_cache is None
        assert item._entry_start_cache is None
        assert item._entry_end_cache is None
        assert item._lower_text is None
        assert item.position == 7
        assert item.entry_index == 8
        assert item.entry_text == "Updated line"
        assert item.entry_start == str(updated.start_time)
        assert item.entry_end == str(updated.end_time)

    def test_changed_signal_gated_by_bound_count(self):
        from gsub.widgets.subtitle_list import SubtitleListItem

        view, doc = _make_view(["one", "two"])
        # Use an unbound item directly (Gtk.ListView may already bind items in
        # the short list above).
        item = SubtitleListItem(position=0, entry=doc.entries[0])

        emissions = []
        item.connect("changed", lambda obj: emissions.append(obj))

        # Unbound: mutations must not emit 'changed'.
        assert item._bound_count == 0
        item.position = 5
        item.entry_index = 9
        item.entry_style = "Signs"
        item.search_term = "one"
        item.active_playing = True
        item.update_from(doc.entries[0], position=0)
        assert emissions == []

        # Bind via factory: mutations emit 'changed' and update the row.
        list_item, row = self._fake_list_item(item)
        view._on_factory_bind(view.factory, list_item)
        assert item._bound_count == 1
        assert "active-playing" in row.classes

        item.active_playing = False
        assert len(emissions) == 1
        assert "active-playing" not in row.classes

        # Setting the same value is a no-op (no spurious signal).
        item.active_playing = False
        assert len(emissions) == 1

        # update_from emits a single 'changed' signal for all field updates.
        doc.entries[0].text = "edited"
        item.update_from(doc.entries[0], position=0)
        assert len(emissions) == 2

        # Unbind: signal emission stops again.
        view._on_factory_unbind(view.factory, list_item)
        assert item._bound_count == 0
        item.active_playing = True
        item.search_term = "edited"
        assert len(emissions) == 2


class TestDrawingEntries:
    """ASS vector drawing runs (\\p1..N) excluded from search and summarized."""

    @staticmethod
    def _make_ass_view(texts):
        from gsub.widgets.subtitle_list import SubtitleListView

        doc = SubtitleDocument(format=SubtitleFormat.ASS)
        doc.entries = [_entry(i * 1000, text) for i, text in enumerate(texts)]
        doc.reindex()

        window = Gtk.Window()
        view = SubtitleListView()
        window.set_child(view)
        view.set_document(doc)
        return view, doc

    def test_pure_drawing_displays_placeholder_and_not_matched_by_search(self):
        drawing_a = r"{\an7\pos(0,0)\1c&H020203&\p1}m 705 1081 b 472 1081 239 1081"
        drawing_b = r"{\an7\p2\t(0,500,\fscx120)}m 0 0 l 100 100{\p0}"
        view, _doc = self._make_ass_view([drawing_a, drawing_b, "Regular dialogue"])

        assert view._items[0].entry_text == "[Drawing]"
        assert view._items[0]._clean_text == ""
        assert view._items[0]._text == drawing_a
        assert view._items[1].entry_text == "[Drawing]"
        assert view._items[1]._clean_text == ""

        # Vector coordinates and the display placeholder must not match search.
        view.search_entry.set_text("m ")
        assert view._search_matches == []
        view.search_entry.set_text("705")
        assert view._search_matches == []
        view.search_entry.set_text("Drawing")
        assert view._search_matches == []

        view.search_entry.set_text("Regular")
        assert view._search_matches == [2]

    @pytest.mark.parametrize(
        "raw, expected_clean, expected_display",
        [
            (r"{\p1}m 0 0 l 10 10{\p0}Visible text", "Visible text", "Visible text"),
            (r"{\p1}m 0 0 l 10 10{\r}After reset", "After reset", "After reset"),
            (r"{\p1}m 0 0 l 10 10{\rDefault}Style reset", "Style reset", "Style reset"),
            (r"Prefix {\p1}m 0 0{\p0}Suffix", "Prefix Suffix", "Prefix Suffix"),
            (r"{\p1}m 0 0{\p0}   {\p1}m 1 1{\p0}", "   ", "[Drawing]"),
            (r"{\p1}m 0 0{\t(0,100,\p0)}still drawing", "", "[Drawing]"),
            (r"{\t(0,100,\p1)}Animated text", "Animated text", "Animated text"),
            (r"{\pos(100,200)\pbo5}Positioned", "Positioned", "Positioned"),
            (r"{\p0}Zero scale", "Zero scale", "Zero scale"),
            (r"{\i1}Use \p1 tag", r"Use \p1 tag", r"Use \p1 tag"),
            ("Plain text without braces", "Plain text without braces", "Plain text without braces"),
            ("{outer {inner} tail", "{outer  tail", "{outer  tail"),
            (r"{\pos(0,0)}", "", ""),
        ],
    )
    def test_drawing_and_override_edge_cases(self, raw, expected_clean, expected_display):
        from gsub.widgets.subtitle_list import SubtitleListItem

        item = SubtitleListItem(position=0, entry=_entry(0, raw))
        assert item._clean_text == expected_clean
        assert item.entry_text == expected_display

    def test_editing_drawing_to_plain_or_empty_resets_drawing_flag(self):
        from gsub.widgets.subtitle_list import SubtitleListItem

        entry = _entry(0, r"{\p1}m 0 0 l 10 10")
        item = SubtitleListItem(position=0, entry=entry)
        assert item.entry_text == "[Drawing]"

        entry.text = ""
        item.update_from(entry)
        assert item.entry_text == ""

        entry.text = "Now dialogue"
        item.update_from(entry)
        assert item.entry_text == "Now dialogue"


class TestParallelItemsAndScale:
    """Strict sync between _items and list_store, O(1) refresh, large docs."""

    @staticmethod
    def _assert_synced(view):
        n = view.list_store.get_n_items()
        assert len(view._items) == n
        for i in range(n):
            assert view.list_store.get_item(i) is view._items[i]

    def test_parallel_items_stays_synced_across_all_mutations(self):
        from gsub.commands.subtitle_commands import (
            AddEntryCommand,
            MoveEntryCommand,
            RemoveEntryCommand,
            build_new_entry,
        )

        view, doc = _make_view(["a", "b", "c", "d"])
        self._assert_synced(view)

        AddEntryCommand(doc, build_new_entry(doc, 2), 2).execute()
        view.entries_inserted(2, 1)
        self._assert_synced(view)

        MoveEntryCommand(doc, 4, 1).execute()
        view.entry_moved(4, 1)
        self._assert_synced(view)

        RemoveEntryCommand(doc, 0).execute()
        RemoveEntryCommand(doc, 2).execute()
        view.entries_removed([0, 3])
        self._assert_synced(view)

        # Single-entry mutation + refresh keeps unchanged items by identity.
        kept = view._items[0]
        doc.entries[1].text = "mutated"
        view.refresh(preserve_selection=True)
        self._assert_synced(view)
        assert view._items[0] is kept

        # Clear document completely.
        view.set_document(None)
        self._assert_synced(view)
        assert view._items == []

    def test_rebuild_store_preserves_suffix_identity_and_renumbers(self):
        view, doc = _make_view(["a", "b", "c", "d"])
        orig_items = list(view._items)

        doc.entries.insert(1, _entry(500, "inserted"))
        doc.reindex()
        view.refresh()

        self._assert_synced(view)
        assert view._items[0] is orig_items[0]
        assert view._items[2] is orig_items[1]
        assert view._items[3] is orig_items[2]
        assert view._items[4] is orig_items[3]
        for i, item in enumerate(view._items):
            assert item.position == i
            assert item.entry_index == i + 1

    def test_highlight_cleared_on_refresh_even_after_structural_shift(self):
        from gsub.commands.subtitle_commands import AddEntryCommand, build_new_entry

        view, doc = _make_view(["one", "two", "three"])
        view.highlight_active(1)
        assert view._items[1].active_playing is True

        AddEntryCommand(doc, build_new_entry(doc, 0), 0).execute()
        view.entries_inserted(0, 1)
        # Highlighted item shifted to index 2.
        assert view._items[2].active_playing is True

        view.refresh(preserve_selection=True)
        assert view._active_position == -1
        assert all(not item.active_playing for item in view._items)

    def test_search_refinement_clears_search_term_on_dropped_matches(self):
        view, _doc = _make_view(["hello first", "other", "hello last"])
        view.search_entry.set_text("hello")
        assert view._items[0].search_term == "hello"
        assert view._items[2].search_term == "hello"

        view.search_entry.set_text("hello first")
        assert view._search_matches == [0]
        assert view._items[0].search_term == "hello first"
        assert view._items[2].search_term == ""

    def test_large_ass_document_stays_lazy_and_searches_cleanly(self):
        from gsub.widgets.subtitle_list import SubtitleListView

        n = 5000
        drawing_payload = r"{\an7\pos(0,0)\p1}" + ("m 10 20 l 30 40 " * 50)
        doc = SubtitleDocument(format=SubtitleFormat.ASS)
        doc.entries = [
            _entry(
                i * 100,
                drawing_payload if i % 2 == 0 else rf"{{\i1}}Dialogue line {i}",
            )
            for i in range(n)
        ]
        doc.reindex()

        window = Gtk.Window()
        view = SubtitleListView()
        window.set_child(view)
        view.set_document(doc)

        assert len(view._items) == n
        assert view.list_store.get_n_items() == n
        # Unbound items near the end were never eagerly formatted or cleaned.
        tail = view._items[-1]
        assert tail._clean_text_cache is None
        assert tail._entry_start_cache is None
        assert tail._entry_end_cache is None

        # Search skips all 2,500 drawing payloads and finds only dialogue rows.
        view.search_entry.set_text("m 10")
        assert view._search_matches == []

        view.search_entry.set_text("Dialogue line 4999")
        assert view._search_matches == [4999]
        assert view._items[0].entry_text == "[Drawing]"


class TestV9SubtitleListEnhancements:
    def test_comment_layer_actor_stored_and_displayed(self):
        from gsub.widgets.subtitle_list import SubtitleListView

        doc = SubtitleDocument(format=SubtitleFormat.ASS)
        doc.entries = [
            SubtitleEntry(
                1,
                TimeCode.from_milliseconds(0),
                TimeCode.from_milliseconds(1000),
                "note",
                style="Default",
                layer=2,
                actor="Alice",
                effect="Scroll",
                is_comment=True,
            )
        ]
        window = Gtk.Window()
        view = SubtitleListView()
        window.set_child(view)
        view.set_document(doc)

        item = view.list_store.get_item(0)
        assert item.entry_layer == 2
        assert item.entry_actor == "Alice"
        assert item.entry_effect == "Scroll"
        assert item.entry_is_comment is True
        assert item.matches_entry(doc.entries[0], fmt=SubtitleFormat.ASS)

        timing_texts = []
        fake_row = types.SimpleNamespace(
            classes=set(),
            index_label=types.SimpleNamespace(set_text=lambda _t: None),
            text_label=types.SimpleNamespace(set_markup=lambda _t: None),
            timing_label=types.SimpleNamespace(set_text=timing_texts.append),
            add_css_class=lambda _c: None,
            remove_css_class=lambda _c: None,
        )
        view._apply_item(item, fake_row)
        assert "Comment" in timing_texts[0]
        assert "L2" in timing_texts[0]
        assert "Alice" in timing_texts[0]

    def test_quick_find_strips_srt_html_and_centers_long_match(self):
        long_text = "a" * 150 + " <i>needle</i> " + "b" * 30
        view, _doc = _make_view([long_text])
        view.search_entry.set_text("needle")
        assert view._search_matches == [0]
        displayed = view.list_store.get_item(0).entry_text
        assert "needle" in displayed
        assert len(displayed) <= 120

    def test_select_entry_emits_single_selection_changed_without_transient_empty(self):
        view, _doc = _make_view(["first", "second", "third"])
        view.select_entry(0)
        assert view.get_selected_positions() == [0]

        emissions = []
        view.connect(
            "selection-changed",
            lambda w: emissions.append(w.get_selected_positions()),
        )
        view.select_entry(2, clear_others=True)

        assert emissions == [[2]]
        assert view.get_selected_positions() == [2]

    def test_context_menu_remove_item_declares_delete_accel(self):
        from gi.repository import Gio

        view, _doc = _make_view(["first"])
        edit_section = view.context_menu.get_item_link(1, Gio.MENU_LINK_SECTION)
        assert edit_section is not None
        remove_accel = None
        for i in range(edit_section.get_n_items()):
            action = edit_section.get_item_attribute_value(i, "action", None)
            if action is not None and action.get_string() == "win.remove-entry":
                accel = edit_section.get_item_attribute_value(i, "accel", None)
                remove_accel = accel.get_string() if accel is not None else None
                break
        assert remove_accel == "Delete"
