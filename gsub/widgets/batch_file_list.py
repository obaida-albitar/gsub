"""
Batch file list widget for managing multiple subtitle files.
"""

import os

import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')

from gi.repository import Gtk, Adw, Gio, GLib, GObject, Gdk  # noqa: E402
from gsub.batch_logic import batch_format_label  # noqa: E402
from gsub.logger import get_logger  # noqa: E402
from gsub.models import SubtitleDocument  # noqa: E402
from gsub.resources import get_translator, template_resource_path  # noqa: E402

_ = get_translator()

logger = get_logger(__name__)


class BatchFileItem(GObject.GObject):
    """Data model for a single file in the batch list."""

    __gtype_name__ = 'BatchFileItem'

    __gsignals__ = {
        'changed': (GObject.SignalFlags.RUN_FIRST, None, ()),
    }

    modified = GObject.Property(type=bool, default=False)
    file_path = GObject.Property(type=str, default="")

    def __init__(self, document: SubtitleDocument, file_path: str):
        super().__init__()
        self.document = document
        self.file_path = file_path
        self.selected = True
        self.modified = False

    def notify_changed(self):
        """Emit 'changed' so bound list rows refresh format, count, and path."""
        self.emit('changed')

    @property
    def filename(self):
        return os.path.basename(self.file_path)

    @property
    def format_name(self):
        return self.document.format.value.upper()

    @property
    def entry_count(self):
        return len(self.document.entries)


@Gtk.Template(resource_path=template_resource_path('batch-file-list'))
class BatchFileList(Adw.Bin):
    """
    Widget displaying a list of loaded subtitle files with checkboxes.
    Shows filename, format badge, entry count, and modified status.
    """

    __gtype_name__ = 'GsubBatchFileList'

    __gsignals__ = {
        'selection-changed': (GObject.SignalFlags.RUN_FIRST, None, ()),
        'files-changed': (GObject.SignalFlags.RUN_FIRST, None, ()),
        'add-files-requested': (GObject.SignalFlags.RUN_FIRST, None, ()),
        'open-in-editor': (GObject.SignalFlags.RUN_FIRST, None, (object,)),
    }

    stack = Gtk.Template.Child()
    file_count_label = Gtk.Template.Child()
    format_badge = Gtk.Template.Child()
    select_all_button = Gtk.Template.Child()
    deselect_all_button = Gtk.Template.Child()
    remove_button = Gtk.Template.Child()
    list_view = Gtk.Template.Child()
    empty_page = Gtk.Template.Child()
    add_files_button = Gtk.Template.Child()

    def __init__(self):
        super().__init__()
        self._files: list[BatchFileItem] = []
        # The application supplies Save/Discard/Cancel; standalone widgets
        # retain their existing clear-all confirmation.
        self.confirm_removal = None

        self._list_store = Gio.ListStore.new(BatchFileItem)
        self._selection = Gtk.SingleSelection.new(self._list_store)
        self._selection.connect('selection-changed', lambda *_a: self._update_remove_sensitivity())
        self.list_view.set_model(self._selection)
        self.list_view.set_factory(self._create_factory())

        self._setup_context_menu()

        self.update_ui()

    def _setup_context_menu(self):
        """Right-click menu + Delete keys for removing or opening files."""
        actions = Gio.SimpleActionGroup()
        open_action = Gio.SimpleAction.new('open-in-editor', None)
        open_action.connect('activate', lambda *a: self._open_selected_in_editor())
        remove_action = Gio.SimpleAction.new('remove-file', None)
        remove_action.connect('activate', lambda *a: self.remove_selected())
        clear_action = Gio.SimpleAction.new('clear-all', None)
        clear_action.connect('activate', lambda *a: self._request_clear_all())
        actions.add_action(open_action)
        actions.add_action(remove_action)
        actions.add_action(clear_action)
        self.insert_action_group('batch-list', actions)

        menu = Gio.Menu()
        open_item = Gio.MenuItem.new(_('Open in Editor'), 'batch-list.open-in-editor')
        menu.append_item(open_item)
        remove_item = Gio.MenuItem.new(_('Remove File'), 'batch-list.remove-file')
        remove_item.set_attribute_value('accel', GLib.Variant.new_string('Delete'))
        menu.append_item(remove_item)
        clear_item = Gio.MenuItem.new(_('Clear All'), 'batch-list.clear-all')
        clear_item.set_attribute_value(
            'accel', GLib.Variant.new_string('<Primary><Shift>Delete'))
        menu.append_item(clear_item)

        self.context_popover = Gtk.PopoverMenu.new_from_model(menu)
        self.context_popover.set_has_arrow(False)
        self.context_popover.set_parent(self.list_view)

        right_click = Gtk.GestureClick.new()
        right_click.set_button(3)
        right_click.connect('pressed', self._on_right_click)
        self.list_view.add_controller(right_click)

        key_controller = Gtk.EventControllerKey.new()
        key_controller.connect('key-pressed', self._on_key_pressed)
        self.list_view.add_controller(key_controller)

    def _open_selected_in_editor(self):
        item = self.get_selected_item()
        if item is not None:
            self.emit('open-in-editor', item)

    def _on_right_click(self, gesture, n_press, x, y):
        """Select the row under the pointer and show the context menu."""
        if self.file_count == 0:
            return
        self._select_row_at(x, y)
        rect = Gdk.Rectangle()
        rect.x = x
        rect.y = y
        rect.width = 1
        rect.height = 1
        self.context_popover.set_pointing_to(rect)
        self.context_popover.popup()

    def _select_row_at(self, x, y):
        """Move the list selection to the row widget under (x, y)."""
        widget = self.list_view.pick(x, y, Gtk.PickFlags.DEFAULT)
        while widget is not None and not isinstance(widget, BatchFileRow):
            widget = widget.get_parent()
        item = widget.get_item() if widget is not None else None
        if item is not None:
            found, pos = self._list_store.find(item)
            if found:
                self._selection.select_item(pos, True)

    def _on_key_pressed(self, controller, keyval, keycode, state):
        """Delete removes the selected file; Ctrl+Shift+Delete clears all."""
        if self.file_count == 0:
            return False
        if keyval not in (Gdk.KEY_Delete, Gdk.KEY_KP_Delete):
            return False
        mods = state & Gtk.accelerator_get_default_mod_mask()
        if mods == (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK):
            self._request_clear_all()
            return True
        if mods == 0:
            self.remove_selected()
            return True
        return False

    def _create_factory(self):
        factory = Gtk.SignalListItemFactory()
        factory.connect('setup', self._on_factory_setup)
        factory.connect('bind', self._on_factory_bind)
        factory.connect('unbind', self._on_factory_unbind)
        return factory

    def _on_factory_setup(self, factory, list_item):
        row = BatchFileRow()
        list_item.set_child(row)

    def _on_factory_bind(self, factory, list_item):
        row = list_item.get_child()
        item = list_item.get_item()
        row.bind(item, self._on_checkbox_toggled)

    def _on_factory_unbind(self, factory, list_item):
        row = list_item.get_child()
        row.unbind()

    def _on_checkbox_toggled(self, item):
        self.emit('selection-changed')

    @Gtk.Template.Callback()
    def on_select_all_clicked(self, _button):
        self.select_all()

    @Gtk.Template.Callback()
    def on_deselect_all_clicked(self, _button):
        self.deselect_all()

    @Gtk.Template.Callback()
    def on_remove_clicked(self, _button):
        self.remove_selected()

    @Gtk.Template.Callback()
    def on_add_files_clicked(self, _button):
        self.emit('add-files-requested')

    def has_file(self, file_path: str) -> bool:
        """Return True if ``file_path`` (realpath-normalized) is already in the batch."""
        target = os.path.realpath(file_path)
        return any(os.path.realpath(item.file_path) == target for item in self._files)

    def select_all(self):
        """Check every file in the batch list."""
        changed = False
        for item in self._files:
            if not item.selected:
                item.selected = True
                item.notify_changed()
                changed = True
        if changed:
            self.emit('selection-changed')

    def deselect_all(self):
        """Uncheck every file in the batch list."""
        changed = False
        for item in self._files:
            if item.selected:
                item.selected = False
                item.notify_changed()
                changed = True
        if changed:
            self.emit('selection-changed')

    def refresh_items(self):
        """Notify bound rows to refresh their labels/badges from item documents."""
        for item in self._files:
            item.notify_changed()
        self.update_ui()

    def add_file(self, document: SubtitleDocument, file_path: str):
        """Add a file to the batch list."""
        item = BatchFileItem(document, file_path)
        self._files.append(item)
        self._list_store.append(item)
        self.update_ui()
        self.emit('files-changed')

    def remove_file(self, item: BatchFileItem):
        """Remove a file from the batch list."""
        found, pos = self._list_store.find(item)
        if found:
            self._list_store.remove(pos)
        self._files.remove(item)
        self.update_ui()
        self.emit('files-changed')

    def clear(self):
        """Remove all files from the batch list."""
        self._list_store.remove_all()
        self._files.clear()
        self.update_ui()
        self.emit('files-changed')

    def get_selected_item(self) -> BatchFileItem | None:
        """The item currently selected in the list view."""
        return self._selection.get_selected_item()

    def remove_selected(self):
        """Remove the file selected in the list view (context menu / Delete)."""
        item = self.get_selected_item()
        if item is not None:
            if self.confirm_removal is not None:
                self.confirm_removal([item], lambda: self.remove_file(item))
            else:
                self.remove_file(item)

    def _request_clear_all(self):
        """Clear the list, confirming first when unsaved changes exist."""
        if self.confirm_removal is not None:
            self.confirm_removal(self.get_all_files(), self.clear)
            return
        if any(f.modified or f.document.modified for f in self._files):
            dialog = Adw.AlertDialog.new(
                _('Remove All Files?'),
                _('Some files have unsaved changes that will be lost.'))
            dialog.add_response('cancel', _('Cancel'))
            dialog.add_response('remove', _('Remove All'))
            dialog.set_response_appearance(
                'remove', Adw.ResponseAppearance.DESTRUCTIVE)
            dialog.choose(self.get_root() or self, None,
                          self._on_clear_all_response)
        else:
            self.clear()

    def _on_clear_all_response(self, dialog, result):
        try:
            if dialog.choose_finish(result) == 'remove':
                self.clear()
        except Exception:
            pass  # Dialog dismissed

    @property
    def file_count(self):
        return len(self._files)

    def get_selected_files(self) -> list[BatchFileItem]:
        """Get all files that have their checkbox checked."""
        return [f for f in self._files if f.selected]

    def get_all_files(self) -> list[BatchFileItem]:
        """Get all files in the batch list."""
        return list(self._files)

    def _update_remove_sensitivity(self):
        self.remove_button.set_sensitive(self.get_selected_item() is not None)

    def update_ui(self):
        """Refresh the UI state (file count, format badge, visibility)."""
        count = len(self._files)
        self.file_count_label.set_text(f"{count} file{'s' if count != 1 else ''}")

        has_files = count > 0
        self.select_all_button.set_sensitive(has_files)
        self.deselect_all_button.set_sensitive(has_files)
        self._update_remove_sensitivity()

        if count == 0:
            self.stack.set_visible_child_name("empty")
            self.format_badge.set_text("")
        else:
            self.stack.set_visible_child_name("list")
            label = batch_format_label(f.document for f in self._files)
            if label == "Mixed":
                self.format_badge.set_text("Mixed")
            elif label:
                self.format_badge.set_text(f"All {label}")
            else:
                self.format_badge.set_text("")


@Gtk.Template(resource_path=template_resource_path('batch-file-row'))
class BatchFileRow(Gtk.Box):
    """A single row in the batch file list."""

    __gtype_name__ = 'GsubBatchFileRow'

    check = Gtk.Template.Child()
    title_label = Gtk.Template.Child()
    subtitle_label = Gtk.Template.Child()
    format_label = Gtk.Template.Child()
    count_label = Gtk.Template.Child()
    modified_icon = Gtk.Template.Child()

    def __init__(self):
        super().__init__()
        self._use_markup = False
        self._item = None
        self._callback = None
        self._handlers: list[int] = []
        self._binding = False
        self.check.connect('toggled', self._on_toggled)

    def get_title(self) -> str:
        return self.title_label.get_text()

    def set_title(self, title: str) -> None:
        text = title or ""
        if self._use_markup:
            self.title_label.set_markup(text)
        else:
            self.title_label.set_text(text)

    def get_subtitle(self) -> str:
        return self.subtitle_label.get_text()

    def set_subtitle(self, subtitle: str) -> None:
        text = subtitle or ""
        if self._use_markup:
            self.subtitle_label.set_markup(text)
        else:
            self.subtitle_label.set_text(text)
        self.subtitle_label.set_visible(bool(text))

    def get_use_markup(self) -> bool:
        return self._use_markup

    def set_use_markup(self, use_markup: bool) -> None:
        self._use_markup = bool(use_markup)
        self.title_label.set_use_markup(self._use_markup)
        self.subtitle_label.set_use_markup(self._use_markup)

    def do_grab_focus(self):
        """Focus the interactive checkbox when keyboard focus lands on the row."""
        return self.check.grab_focus()

    def _apply_item(self, item: BatchFileItem):
        self._binding = True
        try:
            self.set_title(item.filename)
            self.set_subtitle(item.file_path)
            if self.check.get_active() != bool(item.selected):
                self.check.set_active(bool(item.selected))
            self.format_label.set_text(item.format_name)
            self.count_label.set_text(f"{item.entry_count} entries")
            self.modified_icon.set_visible(item.modified)
        finally:
            self._binding = False

    def bind(self, item: BatchFileItem, callback):
        self.unbind()
        self._item = item
        self._callback = callback
        self._apply_item(item)
        self._handlers = [
            item.connect("notify::modified", lambda obj, _pspec: self._apply_item(obj)),
            item.connect("notify::file-path", lambda obj, _pspec: self._apply_item(obj)),
            item.connect("changed", lambda obj: self._apply_item(obj)),
        ]

    def unbind(self):
        if self._item is not None:
            for handler_id in self._handlers:
                self._item.disconnect(handler_id)
        self._handlers.clear()
        self._item = None
        self._callback = None

    def get_item(self) -> BatchFileItem | None:
        """The item currently bound to this row (None when recycled)."""
        return self._item

    def _on_toggled(self, check):
        if self._binding:
            return
        if self._item:
            self._item.selected = check.get_active()
            if self._callback:
                self._callback(self._item)
