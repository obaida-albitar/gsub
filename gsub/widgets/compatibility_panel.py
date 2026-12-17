"""
Compatibility panel widget.

Displays a list of :class:`CompatIssue` entries produced by the headless
ASS/SSA compatibility validator, with optional per-issue "Fix", "Fix All",
and click-to-jump navigation actions.
"""

from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Gtk, GLib  # noqa: E402

from gsub.resources import get_translator, template_resource_path  # noqa: E402
from gsub.parsers.ass_validator import CompatIssue, CompatSeverity  # noqa: E402

_ = get_translator()

PAGE_SIZE = 200

_SEVERITY_ICONS = {
    CompatSeverity.ERROR: "dialog-error-symbolic",
    CompatSeverity.WARNING: "dialog-warning-symbolic",
    CompatSeverity.INFO: "dialog-information-symbolic",
}


@Gtk.Template(resource_path=template_resource_path('compatibility-panel'))
class CompatibilityPanel(Gtk.Box):
    """Widget listing compatibility issues for the current document."""

    __gtype_name__ = 'CompatibilityPanel'

    PAGE_SIZE = PAGE_SIZE

    issues_box = Gtk.Template.Child()
    empty_label = Gtk.Template.Child()
    scrolled = Gtk.Template.Child()
    count_label = Gtk.Template.Child()
    fix_all_button = Gtk.Template.Child()

    def __init__(self):
        super().__init__()

        self.on_fix: Optional[Callable[[CompatIssue], None]] = None
        self.on_select: Optional[Callable[[int], None]] = None
        self.on_fix_all: Optional[Callable[[], None]] = None
        self._all_issues: list = []
        self._rendered_count: int = 0
        self._show_more_button = None

        self.fix_all_button.connect("clicked", self._on_fix_all_clicked)

    def set_issues(self, issues: list):
        """Replace the displayed issues.

        Shows the empty placeholder when there are no issues. For large issue
        lists, rows are rendered in pages of ``PAGE_SIZE`` with a "Show more"
        button so GTK never constructs tens of thousands of widgets upfront.
        """
        while (child := self.issues_box.get_first_child()) is not None:
            self.issues_box.remove(child)
        self._show_more_button = None
        self._all_issues = list(issues) if issues else []
        self._rendered_count = 0

        has_fixable = any(issue.fix is not None for issue in self._all_issues)
        self.fix_all_button.set_visible(has_fixable)
        self.fix_all_button.set_sensitive(has_fixable)

        if not self._all_issues:
            self.count_label.set_text(_("No compatibility issues found"))
            self.empty_label.set_visible(True)
            self.scrolled.set_visible(False)
            return

        counts = {CompatSeverity.ERROR: 0, CompatSeverity.WARNING: 0,
                  CompatSeverity.INFO: 0}
        for issue in self._all_issues:
            counts[issue.severity] += 1
        parts = []
        if counts[CompatSeverity.ERROR]:
            parts.append(_("%d error") % counts[CompatSeverity.ERROR])
        if counts[CompatSeverity.WARNING]:
            parts.append(_("%d warning") % counts[CompatSeverity.WARNING])
        if counts[CompatSeverity.INFO]:
            parts.append(_("%d info") % counts[CompatSeverity.INFO])
        self.count_label.set_text(
            _("%(count)d issue(s): %(summary)s")
            % {"count": len(self._all_issues), "summary": ", ".join(parts)}
        )

        self.empty_label.set_visible(False)
        self.scrolled.set_visible(True)
        self._append_next_page()

    def _append_next_page(self):
        """Render up to ``PAGE_SIZE`` more issue rows and update the pager button."""
        if self._show_more_button is not None:
            self.issues_box.remove(self._show_more_button)
            self._show_more_button = None

        total = len(self._all_issues)
        end = min(self._rendered_count + self.PAGE_SIZE, total)
        for issue in self._all_issues[self._rendered_count:end]:
            self.issues_box.append(self._build_row(issue))
        self._rendered_count = end

        remaining = total - self._rendered_count
        if remaining > 0:
            button = Gtk.Button(label=_("Show more (%d remaining)") % remaining)
            button.set_margin_top(8)
            button.set_margin_bottom(8)
            button.set_margin_start(8)
            button.set_margin_end(8)
            button.set_halign(Gtk.Align.CENTER)
            button.connect("clicked", self._on_show_more_clicked)
            self._show_more_button = button
            self.issues_box.append(button)

    def _on_show_more_clicked(self, _button):
        self._append_next_page()

    def clear(self):
        """Clear all displayed issues."""
        self.set_issues([])

    def _build_row(self, issue: CompatIssue) -> Gtk.Box:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        row.set_margin_top(8)
        row.set_margin_bottom(8)
        row.set_margin_start(8)
        row.set_margin_end(8)

        image = Gtk.Image()
        image.set_from_icon_name(_SEVERITY_ICONS.get(issue.severity, "dialog-information-symbolic"))
        image.set_pixel_size(16)
        image.set_valign(Gtk.Align.START)
        row.append(image)

        label = Gtk.Label()
        label.set_xalign(0)
        label.set_hexpand(True)
        label.set_wrap(True)
        label.set_use_markup(True)
        label.set_valign(Gtk.Align.START)
        # Issue text is arbitrary (style names, "&H..." colors); it must be
        # escaped or Pango fails to parse the markup and drops the text.
        label.set_label("<b>{}</b>\n{}".format(
            GLib.markup_escape_text(issue.location),
            GLib.markup_escape_text(issue.message)))
        row.append(label)

        fix_button = Gtk.Button(label=_("Fix"))
        fix_button.set_valign(Gtk.Align.CENTER)
        fixable = issue.fix is not None
        fix_button.set_visible(fixable)
        fix_button.set_sensitive(fixable)
        if issue.suggestion:
            fix_button.set_tooltip_text(issue.suggestion)
        if fixable:
            fix_button.connect("clicked", self._on_fix_clicked, issue)
        row.append(fix_button)

        if issue.entry_index is not None and issue.entry_index >= 1:
            row.set_cursor_from_name("pointer")
            click = Gtk.GestureClick.new()
            click.set_button(1)
            click.connect("released", self._on_row_released, row, fix_button, issue)
            row.add_controller(click)

        return row

    def _on_row_released(self, _gesture, _n_press, x, y, row: Gtk.Box,
                         fix_button: Gtk.Button, issue: CompatIssue):
        if fix_button.get_visible():
            picked = row.pick(x, y, Gtk.PickFlags.DEFAULT)
            if picked is not None and (picked is fix_button or picked.is_ancestor(fix_button)):
                return
        if callable(self.on_select) and issue.entry_index is not None and issue.entry_index >= 1:
            self.on_select(issue.entry_index - 1)

    def _on_fix_clicked(self, button, issue: CompatIssue):
        if callable(self.on_fix):
            self.on_fix(issue)

    def _on_fix_all_clicked(self, _button):
        if callable(self.on_fix_all):
            self.on_fix_all()
