"""Find/replace dialog with live preview, regex, field search, and command-based edits."""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gtk

from gsub.models import SubtitleFormat
from gsub.resources import get_translator
from gsub.search import (
    SearchOptions,
    build_replace_command,
    find_matches,
    replacement_visible_text,
)

_ = get_translator()

_FIELD_CHOICES: tuple[tuple[str, str], ...] = (
    ("visible", _("Visible Text")),
    ("raw", _("Raw Text / Tags")),
    ("style", _("Style")),
    ("actor", _("Actor")),
    ("effect", _("Effect")),
)


class FindReplaceDialog(Adw.Dialog):
    """Search a document, preview replacements, and apply one undoable edit.

    ``on_apply(command)`` must execute synchronously through the window's
    CommandManager and refresh its views. ``on_select(position)`` navigates to a
    zero-based subtitle position. ``get_selected_positions`` dynamically reads
    the active selection when provided, and ``on_match_highlight(pos, start, end)``
    optionally highlights the current match inside the editor.
    """

    __gtype_name__ = "GsubFindReplaceDialog"
    PREVIEW_LIMIT = 100

    def __init__(
        self,
        parent_window,
        document,
        selected_positions=(),
        on_apply=None,
        on_select=None,
        get_selected_positions=None,
        on_match_highlight=None,
        on_close=None,
    ):
        super().__init__()
        self.parent_window = parent_window
        self.document = document
        self.selected_positions = tuple(sorted(set(selected_positions)))
        self.on_apply = on_apply
        self.on_select = on_select
        self.get_selected_positions = get_selected_positions
        self.on_match_highlight = on_match_highlight
        self.on_close = on_close
        self.matches = []
        self.current_match = -1
        self._refreshing = False
        self._applying = False
        self._syncing_selection = False
        self._last_match_field = "visible"
        self._search_error = None
        self._replacement_error = None
        self.set_title(_("Find and Replace"))
        self.set_content_width(640)
        self.set_content_height(650)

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

        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._on_key_pressed)
        self.add_controller(keys)

        self.search_entry = Gtk.SearchEntry(placeholder_text=_("Find in subtitle text…"))
        self.replace_entry = Gtk.Entry(placeholder_text=_("Replace with (empty removes matches)"))
        if document.format in (SubtitleFormat.ASS, SubtitleFormat.SSA):
            self.replace_entry.set_tooltip_text(
                _("ASS: use \\N or \\n for a line break, and \\h for a nonbreaking space")
            )
        box.append(self.search_entry)
        box.append(self.replace_entry)

        options = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self.case_sensitive = Gtk.CheckButton(label=_("Match case"))
        self.whole_words = Gtk.CheckButton(label=_("Whole words"))
        self.regex_check = Gtk.CheckButton(label=_("Regex"))
        self.selection_only = Gtk.CheckButton(label=_("Selection only"))
        for control in (
            self.case_sensitive,
            self.whole_words,
            self.regex_check,
            self.selection_only,
        ):
            options.append(control)
        box.append(options)

        scope_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        field_label = Gtk.Label(label=_("Search in:"), xalign=0)
        self.field_dropdown = Gtk.DropDown(
            model=Gtk.StringList.new([label for _code, label in _FIELD_CHOICES]),
            hexpand=True,
        )
        scope_row.append(field_label)
        scope_row.append(self.field_dropdown)
        box.append(scope_row)

        self._sync_selection_sensitivity()

        navigation = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.count_label = Gtk.Label(xalign=0, hexpand=True)
        navigation.append(self.count_label)
        self.previous_button = Gtk.Button(
            icon_name="go-up-symbolic", tooltip_text=_("Previous match")
        )
        self.next_button = Gtk.Button(
            icon_name="go-down-symbolic", tooltip_text=_("Next match")
        )
        navigation.append(self.previous_button)
        navigation.append(self.next_button)
        box.append(navigation)

        actions = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL, spacing=6, halign=Gtk.Align.END
        )
        self.replace_button = Gtk.Button(label=_("Replace"))
        self.replace_all_button = Gtk.Button(label=_("Replace All"))
        self.replace_all_button.add_css_class("suggested-action")
        actions.append(self.replace_button)
        actions.append(self.replace_all_button)
        box.append(actions)

        self.preview_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self.preview_list.add_css_class("boxed-list")
        scrolled = Gtk.ScrolledWindow(
            vexpand=True,
            min_content_height=160,
            hscrollbar_policy=Gtk.PolicyType.NEVER,
        )
        scrolled.set_child(self.preview_list)
        box.append(scrolled)
        self.note_label = Gtk.Label(
            label=_(
                "Formatting tags are preserved. Replacement text uses the formatting at the match start."
            ),
            wrap=True,
            xalign=0,
        )
        self.note_label.add_css_class("dim-label")
        box.append(self.note_label)
        self.error_label = Gtk.Label(wrap=True, xalign=0, visible=False)
        self.error_label.add_css_class("error")
        box.append(self.error_label)

        self.search_entry.connect("changed", lambda _entry: self.refresh())
        self.search_entry.connect("activate", lambda _entry: self._move(1))
        self.replace_entry.connect("changed", lambda _entry: self._rebuild_preview())
        for control in (
            self.case_sensitive,
            self.whole_words,
            self.regex_check,
        ):
            control.connect("toggled", lambda _button: self.refresh())
        self.selection_only.connect("toggled", self._on_selection_only_toggled)
        self.field_dropdown.connect("notify::selected", lambda _dd, _pspec: self.refresh())
        self.previous_button.connect("clicked", lambda _button: self._move(-1))
        self.next_button.connect("clicked", lambda _button: self._move(1))
        self.preview_list.connect("row-selected", self._on_preview_selected)
        self.replace_button.connect("clicked", self._replace_one)
        self.replace_all_button.connect("clicked", self._replace_all)
        self.connect("closed", self._on_dialog_closed)
        self.refresh(navigate=False)

    def _on_dialog_closed(self, _dialog):
        if callable(self.on_match_highlight):
            self.on_match_highlight(-1, 0, 0)
        if callable(self.on_close):
            self.on_close()

    def present(self, parent=None):
        self._sync_selection_sensitivity()
        super().present(parent or self.parent_window)
        self.search_entry.grab_focus()

    def _on_key_pressed(self, _controller, keyval, _keycode, state):
        if keyval == Gdk.KEY_Escape and not state & Gtk.accelerator_get_default_mod_mask():
            self.close()
            return True
        return False

    def _current_field(self) -> str:
        idx = int(self.field_dropdown.get_selected())
        if 0 <= idx < len(_FIELD_CHOICES):
            return _FIELD_CHOICES[idx][0]
        return "visible"

    @property
    def current_search_field(self) -> str:
        """Search field of the active match, or the selected dropdown field."""
        if 0 <= self.current_match < len(self.matches):
            return self.matches[self.current_match].field
        return getattr(self, "_last_match_field", None) or self._current_field()

    def _current_selected_positions(self) -> tuple[int, ...]:
        if callable(self.get_selected_positions):
            positions = self.get_selected_positions() or ()
            self.selected_positions = tuple(sorted(set(positions)))
        return self.selected_positions

    def _on_selection_only_toggled(self, _button) -> None:
        if self._syncing_selection:
            return
        self.refresh()

    def _sync_selection_sensitivity(self) -> None:
        positions = self._current_selected_positions()
        has_selection = bool(positions)
        self.selection_only.set_sensitive(has_selection)
        if not has_selection:
            if self.selection_only.get_active():
                self._syncing_selection = True
                try:
                    self.selection_only.set_active(False)
                finally:
                    self._syncing_selection = False
            self.selection_only.set_tooltip_text(_("Select subtitles to search within selection"))
        else:
            self.selection_only.set_tooltip_text("")

    def update_selection(self, positions=None) -> None:
        """Update selection scope dynamically while the dialog is open."""
        if positions is not None:
            self.selected_positions = tuple(sorted(set(positions)))
        was_active = self.selection_only.get_active()
        self._sync_selection_sensitivity()
        if was_active:
            self.refresh(navigate=False)

    def _positions(self):
        return self._current_selected_positions() if self.selection_only.get_active() else None

    def refresh(self, navigate=True):
        """Re-run the search and rebuild the preview from current controls."""
        if self._applying:
            # The initiating replace handler refreshes once the command returns.
            return
        self._sync_selection_sensitivity()
        field_name = self._current_field()
        self._last_match_field = field_name
        options = SearchOptions(
            self.case_sensitive.get_active(),
            self.whole_words.get_active(),
            regex=self.regex_check.get_active(),
            field=field_name,
        )
        self._search_error = None
        try:
            self.matches = find_matches(
                self.document,
                self.search_entry.get_text(),
                options,
                self._positions(),
            )
        except ValueError as error:
            self.matches = []
            self._search_error = str(error)
        self.current_match = 0 if self.matches else -1
        self._rebuild_preview(navigate=navigate)

    def _rebuild_preview(self, navigate=False):
        """Rebuild only the visible preview rows using the current matches."""
        if self._applying:
            return
        self._refreshing = True
        self.error_label.set_visible(False)
        child = self.preview_list.get_first_child()
        while child is not None:
            following = child.get_next_sibling()
            self.preview_list.remove(child)
            child = following

        if self._search_error:
            self._replacement_error = None
            self.note_label.set_text("")
            self._refreshing = False
            self._select_current(False)
            self.error_label.set_text(self._search_error)
            self.error_label.set_visible(True)
            return

        field_name = self._current_field()
        raw_replacement = self.replace_entry.get_text()
        use_regex = self.regex_check.get_active()
        replacement_error = None
        static_replacement = ""
        if not use_regex:
            try:
                static_replacement = replacement_visible_text(
                    raw_replacement,
                    self.document.format,
                    field_name=field_name,
                )
            except ValueError as error:
                replacement_error = str(error)

        for index, match in enumerate(self.matches[: self.PREVIEW_LIMIT]):
            if use_regex:
                try:
                    repl_display = replacement_visible_text(
                        raw_replacement,
                        self.document.format,
                        field_name=field_name,
                        match=match,
                    )
                except ValueError as error:
                    replacement_error = str(error)
                    repl_display = raw_replacement
            else:
                repl_display = static_replacement

            if field_name == "visible":
                title = _("Subtitle {number} · match {match}").format(
                    number=match.position + 1, match=index + 1
                )
            else:
                title = _("Subtitle {number} ({field}) · match {match}").format(
                    number=match.position + 1,
                    field=field_name,
                    match=index + 1,
                )
            row = Adw.ActionRow(title=title)
            row.set_use_markup(False)
            row.set_activatable(True)
            left = max(0, match.start - 35)
            right = min(len(match.visible_text), match.end + 35)
            before = match.visible_text[left:right]
            after = (
                match.visible_text[left : match.start]
                + repl_display
                + match.visible_text[match.end : right]
            )
            row.set_subtitle(
                _("Before: {before}\nAfter: {after}").format(
                    before=self._preview_text(before), after=self._preview_text(after)
                )
            )
            row.set_subtitle_lines(2)
            self.preview_list.append(row)

        if use_regex and not self.matches and raw_replacement:
            try:
                replacement_visible_text(
                    raw_replacement, self.document.format, field_name=field_name
                )
            except ValueError as error:
                replacement_error = str(error)

        self._replacement_error = replacement_error
        if len(self.matches) > self.PREVIEW_LIMIT:
            if field_name == "visible":
                self.note_label.set_text(
                    _(
                        "Showing the first {limit} previews. Navigation and Replace All include every match. Formatting tags are preserved."
                    ).format(limit=self.PREVIEW_LIMIT)
                )
            else:
                self.note_label.set_text(
                    _(
                        "Showing the first {limit} previews. Navigation and Replace All include every match."
                    ).format(limit=self.PREVIEW_LIMIT)
                )
        elif field_name == "visible":
            self.note_label.set_text(
                _(
                    "Formatting tags are preserved. Replacement text uses the formatting at the match start."
                )
            )
        elif field_name == "raw":
            self.note_label.set_text(
                _("Searching raw subtitle text including ASS/SRT formatting tags.")
            )
        else:
            self.note_label.set_text(
                _("Searching subtitle {field} metadata.").format(field=field_name)
            )

        self._refreshing = False
        self._select_current(navigate)
        if replacement_error:
            self.error_label.set_text(replacement_error)
            self.error_label.set_visible(True)

    @staticmethod
    def _preview_text(text):
        return text.replace("\n", " ↵ ")[:160]

    def _select_current(self, navigate=True):
        count = len(self.matches)
        self.count_label.set_text(
            _("{current} of {count} matches").format(
                current=self.current_match + 1, count=count
            )
            if count
            else (
                _("No matches")
                if self.search_entry.get_text()
                else _("Enter text to find")
            )
        )
        for button in (self.previous_button, self.next_button):
            button.set_sensitive(count > 0)
        can_replace = (
            count > 0
            and callable(self.on_apply)
            and not self._search_error
            and not self._replacement_error
        )
        for button in (self.replace_button, self.replace_all_button):
            button.set_sensitive(can_replace)
        self._refreshing = True
        self.preview_list.select_row(
            self.preview_list.get_row_at_index(self.current_match)
            if 0 <= self.current_match < self.PREVIEW_LIMIT
            else None
        )
        self._refreshing = False
        if count and navigate:
            match = self.matches[self.current_match]
            self._last_match_field = match.field
            if callable(self.on_select):
                self.on_select(match.position)
            if callable(self.on_match_highlight):
                if match.field in ("visible", "raw"):
                    self.on_match_highlight(match.position, match.start, match.end)
                else:
                    self.on_match_highlight(-1, 0, 0)
        elif not count:
            self._last_match_field = self._current_field()
            if callable(self.on_match_highlight):
                self.on_match_highlight(-1, 0, 0)

    def _on_preview_selected(self, _list, row):
        if self._refreshing or row is None:
            return
        self.current_match = row.get_index()
        self._select_current()

    def _move(self, direction):
        if self.matches:
            self.current_match = (self.current_match + direction) % len(self.matches)
            self._select_current()

    def _apply(self, matches):
        if not callable(self.on_apply):
            return False
        try:
            command = build_replace_command(
                self.document, matches, self.replace_entry.get_text()
            )
            if command is None:
                self.error_label.set_text(_("The replacement would not change the text."))
                self.error_label.set_visible(True)
                return False
            self._applying = True
            try:
                self.on_apply(command)
            finally:
                self._applying = False
            return True
        except ValueError as error:
            self.refresh(navigate=False)
            self.error_label.set_text(str(error))
            self.error_label.set_visible(True)
            return False

    def _replace_one(self, _button=None):
        if not 0 <= self.current_match < len(self.matches):
            return
        previous = self.matches[self.current_match]
        if self._apply([previous]):
            replacement = replacement_visible_text(
                self.replace_entry.get_text(),
                self.document.format,
                field_name=previous.field,
                match=previous if self.regex_check.get_active() else None,
            )
            following = (previous.position, previous.start + len(replacement))
            self.refresh(navigate=False)
            for index, match in enumerate(self.matches):
                if (match.position, match.start) >= following:
                    self.current_match = index
                    break
            self._select_current()

    def _replace_all(self, _button=None):
        if self.matches and self._apply(self.matches):
            self.refresh()
