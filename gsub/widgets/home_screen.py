"""
Home screen widget with action cards and recent files for single-file or batch workflows.
"""

import os

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, GObject, Gtk  # noqa: E402

from gsub.resources import get_translator, template_resource_path  # noqa: E402

_ = get_translator()


@Gtk.Template(resource_path=template_resource_path("home-screen"))
class HomeScreenView(Adw.Bin):
    """Landing page with action cards and an optional Recent Files list."""

    __gtype_name__ = "GsubHomeScreen"

    __gsignals__ = {
        "open-file": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "open-batch": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "recent-file-activated": (GObject.SignalFlags.RUN_FIRST, None, (str, str)),
        "clear-recent-requested": (GObject.SignalFlags.RUN_FIRST, None, ()),
    }

    # Template children (exposed for tests and programmatic activation).
    open_button = Gtk.Template.Child()
    batch_button = Gtk.Template.Child()
    recent_group = Gtk.Template.Child()
    clear_recent_button = Gtk.Template.Child()

    def __init__(self):
        super().__init__()
        self._recent_rows: list[Adw.ActionRow] = []

    def set_recent_files(self, items: list[dict]) -> None:
        """Populate the Recent Files group (hidden when empty)."""
        for row in self._recent_rows:
            self.recent_group.remove(row)
        self._recent_rows.clear()

        if not items:
            self.recent_group.set_visible(False)
            return

        for item in items:
            path = str(item.get("path") or "")
            if not path:
                continue
            kind = item.get("kind", "subtitle")
            if kind not in ("subtitle", "video"):
                kind = "subtitle"
            row = Adw.ActionRow(
                title=os.path.basename(path) or path,
                subtitle=path,
                activatable=True,
            )
            row.set_use_markup(False)
            icon_name = (
                "video-x-generic-symbolic"
                if kind == "video"
                else "document-edit-symbolic"
            )
            row.add_prefix(Gtk.Image(icon_name=icon_name))
            row.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
            row.connect("activated", self._on_recent_row_activated, path, kind)
            self.recent_group.add(row)
            self._recent_rows.append(row)

        self.recent_group.set_visible(bool(self._recent_rows))

    def _on_recent_row_activated(self, _row, path: str, kind: str) -> None:
        self.emit("recent-file-activated", path, kind)

    @Gtk.Template.Callback()
    def on_open_clicked(self, _button):
        self.emit("open-file")

    @Gtk.Template.Callback()
    def on_batch_clicked(self, _button):
        self.emit("open-batch")

    @Gtk.Template.Callback()
    def on_clear_recent_clicked(self, _button):
        self.emit("clear-recent-requested")
