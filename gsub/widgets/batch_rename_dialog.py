"""
Naming-pattern dialog for batch "Save All As…".
"""

import os
from typing import Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Gtk, Adw  # noqa: E402

from gsub.batch_logic import expand_output_names  # noqa: E402
from gsub.resources import get_translator, template_resource_path  # noqa: E402

_ = get_translator()


@Gtk.Template(resource_path=template_resource_path("batch-rename-dialog"))
class BatchRenameDialog(Adw.Dialog):
    """Lets the user choose an output naming pattern before batch saving.

    The pattern is expanded per file (:func:`expand_output_names`) with a
    live preview of the resulting names. Saving is blocked while the
    expanded names collide (they must stay unique within the batch). When
    ``output_dir`` is provided, existing files on disk are flagged with a
    warning icon in ``preview_group``.
    """

    __gtype_name__ = "GsubBatchRenameDialog"

    pattern_row = Gtk.Template.Child()
    preview_group = Gtk.Template.Child()
    save_button = Gtk.Template.Child()

    # Rows beyond this many are summarized as "and N more" instead of listed.
    PREVIEW_LIMIT = 8

    def __init__(
        self,
        parent_window,
        filenames: list[str],
        output_dir: Optional[str] = None,
        formats: Optional[list] = None,
    ):
        super().__init__()

        self.parent_window = parent_window
        self._filenames = list(filenames)
        self._output_dir = output_dir
        self._formats = list(formats) if formats is not None else None
        self._confirmed = False
        self._preview_rows = []
        self._disk_collisions: list[str] = []

        self.pattern_row.set_text("{name}")
        self.pattern_row.connect("changed", lambda row: self._refresh_preview())
        self._refresh_preview()

    def get_output_names(self) -> list[str]:
        """Expanded output name for each file, in the order given."""
        return expand_output_names(
            self.pattern_row.get_text(),
            self._filenames,
            formats=self._formats,
        )

    def get_disk_collisions(self) -> list[str]:
        """Output filenames that already exist in ``output_dir``."""
        return list(self._disk_collisions)

    def is_confirmed(self) -> bool:
        return self._confirmed

    def _exists_in_output_dir(self, name: str) -> bool:
        if not self._output_dir:
            return False
        return os.path.exists(os.path.join(self._output_dir, name))

    def _refresh_preview(self):
        for row in self._preview_rows:
            self.preview_group.remove(row)
        self._preview_rows = []

        names = self.get_output_names()
        self._disk_collisions = [n for n in names if self._exists_in_output_dir(n)]
        shown = min(len(names), self.PREVIEW_LIMIT)
        for original, new in zip(self._filenames[:shown], names[:shown]):
            row = Adw.ActionRow()
            row.set_use_markup(False)
            row.set_title(new)
            exists_on_disk = self._exists_in_output_dir(new)
            subtitle_parts = []
            if new != original:
                subtitle_parts.append(original)
            if exists_on_disk:
                subtitle_parts.append(_("Already exists in destination folder"))
                warn_icon = Gtk.Image.new_from_icon_name("dialog-warning-symbolic")
                warn_icon.add_css_class("warning-color")
                warn_icon.set_tooltip_text(
                    _("File already exists on disk and may be overwritten")
                )
                row.add_suffix(warn_icon)
            if subtitle_parts:
                row.set_subtitle(" · ".join(subtitle_parts))
            row.set_activatable(False)
            self.preview_group.add(row)
            self._preview_rows.append(row)

        if len(names) > shown:
            more = Adw.ActionRow()
            more.set_title(f"…and {len(names) - shown} more")
            more.set_activatable(False)
            self.preview_group.add(more)
            self._preview_rows.append(more)

        unique = len(set(names)) == len(names)
        if not unique:
            clash = Adw.ActionRow()
            clash.set_title(_("Duplicate output names — try a base name instead of {name}"))
            clash.set_activatable(False)
            icon = Gtk.Image.new_from_icon_name("dialog-warning-symbolic")
            icon.add_css_class("warning-color")
            clash.add_prefix(icon)
            self.preview_group.add(clash)
            self._preview_rows.append(clash)
        elif self._disk_collisions:
            disk_warn = Adw.ActionRow()
            n = len(self._disk_collisions)
            disk_warn.set_title(
                _("%d destination file(s) already exist on disk") % n
            )
            disk_warn.set_subtitle(_("You will be asked to confirm before overwriting"))
            disk_warn.set_activatable(False)
            icon = Gtk.Image.new_from_icon_name("dialog-warning-symbolic")
            icon.add_css_class("warning-color")
            disk_warn.add_prefix(icon)
            self.preview_group.add(disk_warn)
            self._preview_rows.append(disk_warn)

        self.save_button.set_sensitive(unique)

    @Gtk.Template.Callback()
    def on_cancel_clicked(self, _button):
        self.close()

    @Gtk.Template.Callback()
    def on_save(self, _button):
        self._confirmed = True
        self.close()
