"""
Confirmation dialog for batch operations.
"""

from typing import Optional

import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')

from gi.repository import Gtk, Adw  # noqa: E402

from gsub.resources import get_translator, template_resource_path  # noqa: E402

_ = get_translator()


@Gtk.Template(resource_path=template_resource_path('batch-confirm-dialog'))
class BatchConfirmDialog(Adw.Dialog):
    """Confirmation dialog showing summary of batch operations before applying."""

    __gtype_name__ = 'GsubBatchConfirmDialog'

    prefs_page = Gtk.Template.Child()
    summary_group = Gtk.Template.Child()
    files_label = Gtk.Template.Child()

    def __init__(
        self,
        parent_window,
        file_count: int,
        operation_summary: list[str],
        selected_count: int,
        format_name: str,
        clamped_warnings: Optional[list] = None,
    ):
        super().__init__()

        self.parent_window = parent_window
        self._confirmed = False
        self.warnings_group = None

        # Summary group description (depends on counts + format).
        self.summary_group.set_description(
            f"Applying to {selected_count} of {file_count} {format_name} "
            f"file{'s' if file_count != 1 else ''}"
        )

        if operation_summary:
            for line in operation_summary:
                row = Adw.ActionRow()
                row.set_title(line)
                row.set_use_markup(False)
                icon = Gtk.Image.new_from_icon_name("object-select-symbolic")
                icon.add_css_class("success-color")
                row.add_prefix(icon)
                row.set_activatable(False)
                self.summary_group.add(row)
        else:
            row = Adw.ActionRow()
            row.set_title(_("No operations configured"))
            row.set_activatable(False)
            self.summary_group.add(row)

        if clamped_warnings:
            warnings_group = Adw.PreferencesGroup()
            warnings_group.set_title(_("Timing Clamp Warnings"))
            warnings_group.set_description(
                _("Negative shift will clamp cues starting before 0:00:00.00 to zero")
            )
            for item in clamped_warnings:
                row = Adw.ActionRow()
                row.set_use_markup(False)
                row.set_activatable(False)
                if isinstance(item, tuple) and len(item) >= 2:
                    fname, count = item[0], int(item[1])
                    row.set_title(str(fname))
                    row.set_subtitle(
                        _("%d subtitle(s) clamped to 0:00:00.00") % count
                    )
                else:
                    row.set_title(str(item))
                icon = Gtk.Image.new_from_icon_name("dialog-warning-symbolic")
                icon.add_css_class("warning-color")
                row.add_prefix(icon)
                warnings_group.add(row)
            self.prefs_page.add(warnings_group)
            self.warnings_group = warnings_group

        self.files_label.set_label(
            f"{selected_count} file{'s' if selected_count != 1 else ''} will be modified"
        )

    @Gtk.Template.Callback()
    def on_cancel_clicked(self, _button):
        self.close()

    @Gtk.Template.Callback()
    def on_apply(self, _button):
        self._confirmed = True
        self.close()

    def is_confirmed(self) -> bool:
        return self._confirmed
