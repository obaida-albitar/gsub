"""
Dialog widgets for the subtitle editor.
"""

import gi
gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
gi.require_version('PangoCairo', '1.0')

from gi.repository import Gtk, Adw, PangoCairo, Gdk, GLib, GObject
from gsub.commands import (
    TimeShiftCommand,
    ScaleTimingCommand,
    ReplaceASSHeaderCommand,
    BulkEditStyleCommand,
    BulkUpdateStylePropsCommand,
)
from gsub.models import ASSStyle
from gsub.resources import N_, get_ngettext, get_translator, template_resource_path
from gsub.shortcuts import SECTION_ORDER, entries_for_section
from gsub.timing_operations import fps_scale_factor
from gsub.utils import merge_font_families, is_font_installed
from gsub.widgets.style_props_editor import (
    GsubStylePropsEditor,
    ass_color_to_rgba,
    rgba_to_ass_color,
    rgba_to_css,
    update_ass_preview,
    wire_preview_text,
)
from gsub.widgets.style_widgets import (  # noqa: E402
    BORDER_STYLE_CHOICES,
    ENCODING_CHOICES,
    AlignmentGrid,
    ChoiceRow,
)
import copy
from typing import Optional

_ = get_translator()
ngettext = get_ngettext()


_SHIFT_TARGETS: tuple[tuple[str, str], ...] = (
    ("both", N_("Both (Start & End)")),
    ("start", N_("Start Only")),
    ("end", N_("End Only")),
)

_FPS_PRESETS: tuple[tuple[str, Optional[float]], ...] = (
    (N_("23.976 fps (NTSC Film)"), 24000.0 / 1001.0),
    (N_("24.000 fps (Film)"), 24.0),
    (N_("25.000 fps (PAL)"), 25.0),
    (N_("29.970 fps (NTSC)"), 30000.0 / 1001.0),
    (N_("30.000 fps"), 30.0),
    (N_("50.000 fps"), 50.0),
    (N_("59.940 fps"), 60000.0 / 1001.0),
    (N_("60.000 fps"), 60.0),
    (N_("Custom"), None),
)


@Gtk.Template(resource_path=template_resource_path('time-shift'))
class TimeShiftDialog(Adw.Dialog):
    """Dialog for shifting subtitle timing."""

    __gtype_name__ = 'GsubTimeShiftDialog'

    offset_row = Gtk.Template.Child()
    target_row = Gtk.Template.Child()
    back_box = Gtk.Template.Child()
    forward_box = Gtk.Template.Child()
    scope_all = Gtk.Template.Child()
    scope_selected = Gtk.Template.Child()
    scope_from = Gtk.Template.Child()
    scope_all_row = Gtk.Template.Child()
    scope_selected_row = Gtk.Template.Child()
    scope_from_row = Gtk.Template.Child()

    def __init__(self, parent_window):
        super().__init__()

        self.parent_window = parent_window
        self.document = parent_window.document

        self.target_row.set_model(
            Gtk.StringList.new([_(label) for _code, label in _SHIFT_TARGETS])
        )
        self.target_row.set_selected(0)

        # Build the preset buttons (loop-generated with closures).
        for label, value in [("-5s", -5000), ("-1s", -1000), ("-100ms", -100)]:
            button = Gtk.Button(label=label)
            button.connect('clicked', lambda b, v=value: self.offset_row.set_value(self.offset_row.get_value() + v))
            self.back_box.append(button)

        for label, value in [("+100ms", 100), ("+1s", 1000), ("+5s", 5000)]:
            button = Gtk.Button(label=label)
            button.add_css_class("suggested-action")
            button.connect('clicked', lambda b, v=value: self.offset_row.set_value(self.offset_row.get_value() + v))
            self.forward_box.append(button)

        # Group the scope radio buttons (must be wired in code).
        self.scope_selected.set_group(self.scope_all)
        self.scope_from.set_group(self.scope_all)
        self.scope_all_row.set_activatable_widget(self.scope_all)
        self.scope_selected_row.set_activatable_widget(self.scope_selected)
        self.scope_from_row.set_activatable_widget(self.scope_from)

    @property
    def target(self) -> str:
        """Selected timing target: ``'both'``, ``'start'``, or ``'end'``."""
        idx = int(self.target_row.get_selected())
        if 0 <= idx < len(_SHIFT_TARGETS):
            return _SHIFT_TARGETS[idx][0]
        return "both"

    @Gtk.Template.Callback()
    def on_cancel_clicked(self, _button):
        self.close()

    @Gtk.Template.Callback()
    def on_apply(self, _button):
        """Apply the time shift."""
        offset_ms = int(self.offset_row.get_value())

        if offset_ms == 0:
            self.close()
            return

        # Determine which subtitles to shift
        positions = None

        if self.scope_selected.get_active():
            # Only selected subtitles
            positions = self.parent_window.subtitle_list.get_selected_positions()
            if not positions:
                self.close()
                return

        elif self.scope_from.get_active():
            # From first selected to end
            selected_positions = self.parent_window.subtitle_list.get_selected_positions()
            if selected_positions:
                first_pos = min(selected_positions)
                positions = list(range(first_pos, len(self.document.entries)))
            else:
                self.close()
                return

        # Create and execute command
        cmd = TimeShiftCommand(self.document, offset_ms, positions, target=self.target)
        self.parent_window.command_manager.execute(cmd)

        # Update UI - preserve selection
        self.parent_window.subtitle_list.refresh(preserve_selection=True)
        self.parent_window._update_title()
        self.parent_window._document_mutated()
        self.parent_window._refresh_video_preview()
        self.parent_window._show_toast(_("Time shifted by %dms") % offset_ms)

        self.close()


class ScaleTimingDialog(Adw.Dialog):
    """Dialog for framerate (FPS) conversion and linear timing stretch."""

    __gtype_name__ = "GsubScaleTimingDialog"

    def __init__(self, parent_window):
        super().__init__()
        self.parent_window = parent_window
        self.document = parent_window.document
        self._syncing_fps = False

        self.set_title(_("Change Framerate / Stretch Time"))
        self.set_content_width(520)
        self.set_content_height(600)

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar(show_title=True)
        cancel_btn = Gtk.Button(label=_("Cancel"))
        cancel_btn.connect("clicked", lambda _b: self.close())
        self.apply_button = Gtk.Button(label=_("Apply"))
        self.apply_button.add_css_class("suggested-action")
        self.apply_button.connect("clicked", self.on_apply)
        header.pack_start(cancel_btn)
        header.pack_end(self.apply_button)
        toolbar.add_top_bar(header)

        page = Adw.PreferencesPage()
        toolbar.set_content(page)
        self.set_child(toolbar)

        mode_group = Adw.PreferencesGroup(
            title=_("Scaling Method"),
            description=_("Convert between video framerates or stretch timings by a multiplier"),
        )
        self.mode_row = Adw.ComboRow(
            title=_("Mode"),
            model=Gtk.StringList.new([_("FPS Conversion"), _("Direct Multiplier")]),
        )
        mode_group.add(self.mode_row)
        page.add(mode_group)

        self.fps_group = Adw.PreferencesGroup(title=_("Framerate Conversion"))
        preset_labels = [_(label) for label, _val in _FPS_PRESETS]
        self.source_fps_combo = Adw.ComboRow(
            title=_("Source FPS Preset"),
            model=Gtk.StringList.new(preset_labels),
        )
        self.source_fps_spin = Adw.SpinRow(
            title=_("Source FPS"),
            digits=3,
            numeric=True,
            adjustment=Gtk.Adjustment(
                value=24000.0 / 1001.0,
                lower=0.001,
                upper=1000.0,
                step_increment=0.1,
                page_increment=1.0,
            ),
        )
        self.target_fps_combo = Adw.ComboRow(
            title=_("Target FPS Preset"),
            model=Gtk.StringList.new(preset_labels),
        )
        self.target_fps_combo.set_selected(2)  # 25.000 fps default target
        self.target_fps_spin = Adw.SpinRow(
            title=_("Target FPS"),
            digits=3,
            numeric=True,
            adjustment=Gtk.Adjustment(
                value=25.0,
                lower=0.001,
                upper=1000.0,
                step_increment=0.1,
                page_increment=1.0,
            ),
        )
        for row in (
            self.source_fps_combo,
            self.source_fps_spin,
            self.target_fps_combo,
            self.target_fps_spin,
        ):
            self.fps_group.add(row)
        page.add(self.fps_group)

        self.multiplier_group = Adw.PreferencesGroup(
            title=_("Direct Multiplier"),
            visible=False,
        )
        self.multiplier_spin = Adw.SpinRow(
            title=_("Scale Factor"),
            digits=6,
            numeric=True,
            adjustment=Gtk.Adjustment(
                value=1.0,
                lower=0.01,
                upper=100.0,
                step_increment=0.001,
                page_increment=0.05,
            ),
        )
        self.multiplier_spin.set_use_markup(False)
        self.multiplier_spin.set_subtitle(
            _("1.0 keeps original speed; >1.0 stretches, <1.0 compresses")
        )
        self.multiplier_group.add(self.multiplier_spin)
        page.add(self.multiplier_group)

        options_group = Adw.PreferencesGroup(
            title=GLib.markup_escape_text(_("Pivot & Preview"))
        )
        self.pivot_spin = Adw.SpinRow(
            title=_("Pivot Time (ms)"),
            subtitle=_("Anchor timestamp kept fixed during scaling (usually 0)"),
            digits=0,
            numeric=True,
            adjustment=Gtk.Adjustment(
                value=0,
                lower=0,
                upper=86_400_000,
                step_increment=100,
                page_increment=1000,
            ),
        )
        self.factor_preview_row = Adw.ActionRow(
            title=_("Effective Scale Factor"),
            subtitle="1.000000×",
            activatable=False,
        )
        self.factor_preview_row.set_use_markup(False)
        options_group.add(self.pivot_spin)
        options_group.add(self.factor_preview_row)
        page.add(options_group)

        scope_group = Adw.PreferencesGroup(title=_("Apply To"))
        self.scope_all = Gtk.CheckButton(valign=Gtk.Align.CENTER, active=True)
        self.scope_selected = Gtk.CheckButton(valign=Gtk.Align.CENTER)
        self.scope_from = Gtk.CheckButton(valign=Gtk.Align.CENTER)
        self.scope_selected.set_group(self.scope_all)
        self.scope_from.set_group(self.scope_all)

        for title, check in (
            (_("All Subtitles"), self.scope_all),
            (_("Selected Only"), self.scope_selected),
            (_("From Selected to End"), self.scope_from),
        ):
            row = Adw.ActionRow(title=title)
            row.add_prefix(check)
            row.set_activatable_widget(check)
            scope_group.add(row)
        page.add(scope_group)

        self.mode_row.connect("notify::selected", self._on_mode_changed)
        self.source_fps_combo.connect(
            "notify::selected",
            lambda *_a: self._on_preset_selected(self.source_fps_combo, self.source_fps_spin),
        )
        self.target_fps_combo.connect(
            "notify::selected",
            lambda *_a: self._on_preset_selected(self.target_fps_combo, self.target_fps_spin),
        )
        self.source_fps_spin.connect(
            "notify::value",
            lambda *_a: self._on_fps_spin_changed(self.source_fps_combo, self.source_fps_spin),
        )
        self.target_fps_spin.connect(
            "notify::value",
            lambda *_a: self._on_fps_spin_changed(self.target_fps_combo, self.target_fps_spin),
        )
        self.multiplier_spin.connect("notify::value", lambda *_a: self._update_preview())
        self._update_preview()

    def _on_mode_changed(self, *_args) -> None:
        is_fps = int(self.mode_row.get_selected()) == 0
        self.fps_group.set_visible(is_fps)
        self.multiplier_group.set_visible(not is_fps)
        self._update_preview()

    def _on_preset_selected(self, combo: Adw.ComboRow, spin: Adw.SpinRow) -> None:
        if self._syncing_fps:
            return
        idx = int(combo.get_selected())
        if 0 <= idx < len(_FPS_PRESETS):
            val = _FPS_PRESETS[idx][1]
            if val is not None:
                self._syncing_fps = True
                try:
                    spin.set_value(val)
                finally:
                    self._syncing_fps = False
        self._update_preview()

    def _on_fps_spin_changed(self, combo: Adw.ComboRow, spin: Adw.SpinRow) -> None:
        if not self._syncing_fps:
            val = float(spin.get_value())
            matched = len(_FPS_PRESETS) - 1
            for idx, (_label, preset) in enumerate(_FPS_PRESETS):
                if preset is not None and abs(val - preset) < 0.002:
                    matched = idx
                    break
            self._syncing_fps = True
            try:
                combo.set_selected(matched)
            finally:
                self._syncing_fps = False
        self._update_preview()

    def get_factor(self) -> float:
        """Compute the active time-scale factor."""
        if int(self.mode_row.get_selected()) == 0:
            return fps_scale_factor(
                float(self.source_fps_spin.get_value()),
                float(self.target_fps_spin.get_value()),
            )
        return float(self.multiplier_spin.get_value())

    def _update_preview(self) -> None:
        try:
            factor = self.get_factor()
            self.factor_preview_row.set_subtitle(f"{factor:.6f}×")
            self.apply_button.set_sensitive(True)
        except ValueError as exc:
            self.factor_preview_row.set_subtitle(str(exc))
            self.apply_button.set_sensitive(False)

    def _resolve_positions(self):
        if self.scope_selected.get_active():
            return self.parent_window.subtitle_list.get_selected_positions()
        if self.scope_from.get_active():
            selected = self.parent_window.subtitle_list.get_selected_positions()
            if not selected:
                return []
            first_pos = min(selected)
            return list(range(first_pos, len(self.document.entries)))
        return None

    def on_apply(self, _button=None) -> None:
        try:
            factor = self.get_factor()
        except ValueError:
            return
        positions = self._resolve_positions()
        if positions is not None and not positions:
            self.close()
            return
        pivot_ms = int(self.pivot_spin.get_value())
        cmd = ScaleTimingCommand(
            self.document,
            factor,
            pivot_ms=pivot_ms,
            positions=positions,
        )
        if cmd.changed:
            self.parent_window.command_manager.execute(cmd)
            self.parent_window.subtitle_list.refresh(preserve_selection=True)
            self.parent_window._update_title()
            self.parent_window._document_mutated()
            self.parent_window._refresh_video_preview()
            self.parent_window._show_toast(
                _("Scaled subtitle timings by %.4fx") % factor
            )
        self.close()


@Gtk.Template(resource_path=template_resource_path('bulk-apply-style'))
class BulkApplyStyleDialog(Adw.Dialog):
    """Dialog to apply a style to multiple subtitle entries (ASS/SSA)."""

    __gtype_name__ = 'GsubBulkApplyStyleDialog'

    style_row = Gtk.Template.Child()
    scope_selected = Gtk.Template.Child()
    scope_selected_check = Gtk.Template.Child()
    scope_all = Gtk.Template.Child()
    scope_all_check = Gtk.Template.Child()
    scope_from = Gtk.Template.Child()
    scope_from_check = Gtk.Template.Child()

    def __init__(self, parent_window):
        super().__init__()
        self.parent_window = parent_window
        self.document = parent_window.document

        style_names = [s.name for s in (self.document.styles or [])] or ['Default']
        self._style_names = style_names
        self._style_model = Gtk.StringList.new(style_names)
        self.style_row.set_model(self._style_model)

        # Group the scope radio buttons (must be wired in code).
        self.scope_all_check.set_group(self.scope_selected_check)
        self.scope_from_check.set_group(self.scope_selected_check)
        self.scope_selected.set_activatable_widget(self.scope_selected_check)
        self.scope_all.set_activatable_widget(self.scope_all_check)
        self.scope_from.set_activatable_widget(self.scope_from_check)

    @Gtk.Template.Callback()
    def on_cancel_clicked(self, _button):
        self.close()

    def _resolve_positions(self):
        if self.scope_all_check.get_active():
            return list(range(len(self.document.entries)))
        if self.scope_from_check.get_active():
            selected_positions = self.parent_window.subtitle_list.get_selected_positions()
            if not selected_positions:
                return []
            first_pos = min(selected_positions)
            return list(range(first_pos, len(self.document.entries)))

        # default: selected
        return self.parent_window.subtitle_list.get_selected_positions()

    @Gtk.Template.Callback()
    def on_apply(self, _button):
        if not self.document or not self.document.entries:
            self.close()
            return

        positions = self._resolve_positions()
        if not positions:
            self.parent_window._show_toast(_("No subtitles selected"))
            self.close()
            return

        idx = int(self.style_row.get_selected())
        style_name = self._style_names[idx] if 0 <= idx < len(self._style_names) else 'Default'

        cmd = BulkEditStyleCommand(self.document, positions, style_name)
        self.parent_window.command_manager.execute(cmd)

        self.parent_window.subtitle_list.refresh(preserve_selection=True)
        self.parent_window._update_title()
        self.parent_window._document_mutated()
        self.parent_window._refresh_video_preview()
        self.parent_window._show_toast(_("Applied style '%s'") % style_name)

        self.close()


@Gtk.Template(resource_path=template_resource_path('batch-style-props'))
class BatchStylePropsDialog(Adw.Dialog):
    """Dialog to batch-edit style definitions (font, colours, layout) (ASS/SSA).

    Complements :class:`BulkApplyStyleDialog` (right-click), which only
    assigns a style name to lines: this one modifies the style definitions
    themselves on the chosen targets, as a single undo step.
    """

    __gtype_name__ = 'GsubBatchStylePropsDialog'

    prefs_page = Gtk.Template.Child()
    apply_button = Gtk.Template.Child()
    style_row = Gtk.Template.Child()

    def __init__(self, parent_window):
        super().__init__()
        self.parent_window = parent_window
        self.document = parent_window.document

        style_names = [s.name for s in (self.document.styles or [])] or ['Default']
        self._style_names = style_names
        self._style_model = Gtk.StringList.new(style_names)
        self.style_row.set_model(self._style_model)

        # Style property batch editor; its "Selected style" target follows the
        # dropdown above.
        self.style_props = GsubStylePropsEditor()
        self.style_props.set_single_style_source(self._selected_style)
        self.style_props.set_styles(self.document.styles or [])
        self.style_props.connect('changed', lambda *a: self._update_apply_sensitivity())
        self.prefs_page.add(self.style_props)
        self.style_row.connect('notify::selected', lambda *a: self.style_props.sync_single_style())
        self._update_apply_sensitivity()

    @Gtk.Template.Callback()
    def on_cancel_clicked(self, _button):
        self.close()

    def _selected_style(self):
        idx = int(self.style_row.get_selected())
        return self._style_names[idx] if 0 <= idx < len(self._style_names) else None

    def _update_apply_sensitivity(self):
        self.apply_button.set_sensitive(self.style_props.has_changes())

    @Gtk.Template.Callback()
    def on_apply(self, _button):
        self.style_props.flush_pending_edits()
        target_styles = self.style_props.get_target_styles()
        props = self.style_props.get_checked_props()
        if not target_styles or not props:
            self.parent_window._show_toast(_("Nothing to apply"))
            return

        cmd = BulkUpdateStylePropsCommand(self.document, target_styles, props)
        self.parent_window.command_manager.execute(cmd)

        self.parent_window.subtitle_list.refresh(preserve_selection=True)
        self.parent_window._update_title()
        self.parent_window._document_mutated()
        self.parent_window._refresh_video_preview()
        count = len(target_styles)
        self.parent_window._show_toast(
            ngettext("Updated %d style", "Updated %d styles", count) % count
        )

        self.close()


@Gtk.Template(resource_path=template_resource_path('ass-info'))
class ASSInfoDialog(Adw.Dialog):
    """Dialog to edit ASS/SSA Script Info metadata (no styles)."""

    __gtype_name__ = 'GsubASSInfoDialog'

    COMMON_KEYS = [
        ('Title', N_('Title')),
        ('ScriptType', N_('Script Type')),
        ('PlayResX', N_('PlayResX (Width)')),
        ('PlayResY', N_('PlayResY (Height)')),
        ('WrapStyle', N_('Wrap Style')),
        ('ScaledBorderAndShadow', N_('Scaled Border And Shadow')),
        ('YCbCr Matrix', N_('YCbCr Matrix')),
    ]

    # Template children (static editor rows).
    info_group = Gtk.Template.Child()
    info_extra_group = Gtk.Template.Child()
    aegisub_group = Gtk.Template.Child()

    def __init__(self, parent_window):
        super().__init__()
        self.parent_window = parent_window
        self.document = parent_window.document

        # Local editable copies
        self._metadata = copy.deepcopy(self.document.metadata or {})

        # --- Script Info: common keys (built in a loop) ---
        self._info_rows = {}
        for key, label in self.COMMON_KEYS:
            row = Adw.EntryRow()
            row.set_title(_(label))
            row.set_text(str(self._metadata.get(key, "")))
            self.info_group.add(row)
            self._info_rows[key] = row

        # Additional Script Info editor (key/value list, excluding common keys)
        self._script_info_rows = []  # list of (key_entry, value_entry, row)
        common_keys = {k for k, _ in self.COMMON_KEYS}
        self._build_kv_section(
            self.info_extra_group,
            self._script_info_rows,
            {k: v for k, v in self._metadata.items() if k not in common_keys},
        )

        # Aegisub Project Garbage editor (key/value list)
        self._aegisub_rows = []
        self._aegisub_garbage = copy.deepcopy(getattr(self.document, 'aegisub_project_garbage', {}) or {})
        self._build_kv_section(
            self.aegisub_group,
            self._aegisub_rows,
            self._aegisub_garbage,
        )

    @Gtk.Template.Callback()
    def on_cancel_clicked(self, _button):
        self.close()

    def _make_kv_listbox(self) -> Gtk.ListBox:
        listbox = Gtk.ListBox()
        listbox.add_css_class("boxed-list")
        listbox.set_selection_mode(Gtk.SelectionMode.NONE)
        return listbox

    def _build_kv_section(self, group: Adw.PreferencesGroup, store_list: list, initial: dict) -> Gtk.ListBox:
        """Create a key/value ListBox, add it to the group, and populate it."""
        listbox = self._make_kv_listbox()
        group.add(listbox)
        add_row = self._make_add_row(listbox, store_list)
        for k in sorted(initial.keys()):
            self._add_kv_row(listbox, store_list, k, initial[k], add_row)
        listbox.append(add_row)
        return listbox

    def _make_add_row(self, listbox: Gtk.ListBox, store_list: list) -> Gtk.ListBoxRow:
        """Create the persistent 'Add key' row for a key/value ListBox."""
        add_row = Gtk.ListBoxRow()
        add_row.set_activatable(False)
        add_row.set_selectable(False)

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(8)
        box.set_margin_end(8)

        label = Gtk.Label(label=_("Add key"))
        label.set_hexpand(True)
        label.set_xalign(0.0)

        add_btn = Gtk.Button()
        add_btn.set_icon_name("list-add-symbolic")
        add_btn.add_css_class("flat")
        add_btn.add_css_class("circular")
        add_btn.set_valign(Gtk.Align.CENTER)
        add_btn.connect('clicked', lambda _b: self._add_kv_row(listbox, store_list, "", "", add_row))

        box.append(label)
        box.append(add_btn)
        add_row.set_child(box)
        return add_row

    def _add_kv_row(self, listbox: Gtk.ListBox, store_list: list, key: str, value: str, add_row: Gtk.ListBoxRow) -> None:
        """Append a key/value row to a ListBox, inserting it before the Add row."""
        row = Gtk.ListBoxRow()
        row.set_activatable(False)
        row.set_selectable(False)

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(8)
        box.set_margin_end(8)

        key_entry = Gtk.Entry()
        key_entry.set_hexpand(False)
        key_entry.set_width_chars(18)
        key_entry.set_placeholder_text(_("Key"))
        key_entry.set_text(str(key or ""))

        value_entry = Gtk.Entry()
        value_entry.set_hexpand(True)
        value_entry.set_placeholder_text(_("Value"))
        value_entry.set_text(str(value or ""))

        del_btn = Gtk.Button()
        del_btn.set_icon_name("user-trash-symbolic")
        del_btn.add_css_class("flat")
        del_btn.add_css_class("circular")
        del_btn.set_valign(Gtk.Align.CENTER)
        del_btn.connect('clicked', lambda _b: self._remove_kv_row(listbox, store_list, row))

        box.append(key_entry)
        box.append(value_entry)
        box.append(del_btn)
        row.set_child(box)

        add_index = add_row.get_index()
        listbox.insert(row, add_index if add_index >= 0 else -1)
        store_list.append((key_entry, value_entry, row))

    def _remove_kv_row(self, listbox: Gtk.ListBox, store_list: list, row: Gtk.ListBoxRow) -> None:
        listbox.remove(row)
        for i, entry in enumerate(store_list):
            if entry[2] is row:
                store_list.pop(i)
                break

    def _collect_kv_rows(self, rows: list) -> dict:
        out = {}
        for key_entry, value_entry, _row in rows:
            k = key_entry.get_text().strip()
            if not k:
                continue
            out[k] = value_entry.get_text().strip()
        return out

    @Gtk.Template.Callback()
    def on_apply(self, _button):
        # Collect Script Info from dynamic rows
        metadata = self._collect_kv_rows(self._script_info_rows)

        # Also include the common convenience fields (they override if filled)
        for key, _label in self.COMMON_KEYS:
            val = self._info_rows[key].get_text().strip()
            if val:
                metadata[key] = val

        # Aegisub Project Garbage
        aegisub_garbage = self._collect_kv_rows(self._aegisub_rows)

        # Preserve the existing styles (edited via the separate Styles dialog).
        cmd = ReplaceASSHeaderCommand(
            self.document,
            metadata=metadata,
            aegisub_project_garbage=aegisub_garbage,
            styles=self.document.styles,
            fallback_style='Default',
        )
        self.parent_window.command_manager.execute(cmd)

        self.parent_window.subtitle_list.refresh(preserve_selection=True)
        self.parent_window._update_title()
        self.parent_window._document_mutated()
        self.parent_window._refresh_video_preview()
        self.parent_window._show_toast(_("Updated ASS metadata"))

        self.close()


@Gtk.Template(resource_path=template_resource_path('ass-styles'))
class ASSStylesDialog(Adw.Dialog):
    """Dialog to edit ASS/SSA style definitions ([V4+ Styles])."""

    __gtype_name__ = 'GsubASSStylesDialog'

    # Template children (static editor rows).
    error_banner = Gtk.Template.Child()
    style_editor_group = Gtk.Template.Child()
    style_combo = Gtk.Template.Child()
    style_name = Gtk.Template.Child()
    style_font = Gtk.Template.Child()
    style_fontsize = Gtk.Template.Child()
    font_warning = Gtk.Template.Child()
    primary_color_btn = Gtk.Template.Child()
    outline_color_btn = Gtk.Template.Child()
    back_color_btn = Gtk.Template.Child()
    style_bold = Gtk.Template.Child()
    style_italic = Gtk.Template.Child()
    style_underline = Gtk.Template.Child()
    style_strikeout = Gtk.Template.Child()
    style_spacing = Gtk.Template.Child()
    style_angle = Gtk.Template.Child()
    secondary_color_btn = Gtk.Template.Child()
    layout_group = Gtk.Template.Child()
    style_border_style = Gtk.Template.Child()
    style_margin_l = Gtk.Template.Child()
    style_margin_r = Gtk.Template.Child()
    style_margin_v = Gtk.Template.Child()
    style_encoding = Gtk.Template.Child()
    style_scale_x = Gtk.Template.Child()
    style_scale_y = Gtk.Template.Child()
    style_outline_width = Gtk.Template.Child()
    style_shadow = Gtk.Template.Child()
    style_alignment = Gtk.Template.Child()
    preview_expander = Gtk.Template.Child()
    preview_text_view = Gtk.Template.Child()
    preview_text_reset = Gtk.Template.Child()
    preview_label = Gtk.Template.Child()
    preview_frame = Gtk.Template.Child()
    preview_scroller = Gtk.Template.Child()

    def __init__(self, parent_window):
        super().__init__()
        self.parent_window = parent_window
        self.document = parent_window.document

        # Local editable copies of the styles.
        self._styles = [copy.deepcopy(s) for s in (self.document.styles or [])]
        had_styles = bool(self._styles)
        if not self._styles:
            self._styles = [ASSStyle()]

        self._selected_style_index = 0
        self._updating_style_ui = False
        self._preview_css_provider = None
        # Track each original style copy's name at dialog open so style_renames
        # is computed once on Apply without recording keystroke prefixes.
        self._original_names: dict[int, str] = (
            {id(s): s.name for s in self._styles} if had_styles else {}
        )
        self.connect("closed", self._cleanup_preview_css)
        self.connect("destroy", self._cleanup_preview_css)

        # --- Style selector (dropdown) ---
        self._style_model = Gtk.StringList.new([s.name for s in self._styles])
        self.style_combo.set_model(self._style_model)
        self.style_combo.set_selected(self._selected_style_index)
        self.style_combo.connect('notify::selected', self._on_style_selected)

        # Font family dropdown. Always include a style's real font name even if
        # it isn't installed locally, so we never silently overwrite it on save.
        self._installed_fonts = sorted(
            f.get_name() for f in PangoCairo.FontMap.get_default().list_families()
        )
        self._font_families = merge_font_families(
            self._installed_fonts,
            (s.fontname for s in self._styles),
        )
        self._font_model = Gtk.StringList.new(self._font_families)
        self.style_font.set_model(self._font_model)
        self.style_font.connect('notify::selected', self._on_style_field_changed)

        self.style_name.connect('notify::text', self._on_style_field_changed)
        self.style_fontsize.connect('notify::value', self._on_style_field_changed)

        # Color pickers — wired here; the ColorDialog(with-alpha) is in the template.
        self._primary_color_btn = self.primary_color_btn
        self._outline_color_btn = self.outline_color_btn
        self._back_color_btn = self.back_color_btn
        self._secondary_color_btn = self.secondary_color_btn
        self._primary_color_btn.connect('notify::rgba', lambda *a: self._on_color_changed('primary'))
        self._outline_color_btn.connect('notify::rgba', lambda *a: self._on_color_changed('outline'))
        self._back_color_btn.connect('notify::rgba', lambda *a: self._on_color_changed('back'))
        self._secondary_color_btn.connect('notify::rgba', lambda *a: self._on_color_changed('secondary'))

        self.style_bold.connect('notify::active', self._on_style_field_changed)
        self.style_italic.connect('notify::active', self._on_style_field_changed)
        self.style_underline.connect('notify::active', self._on_style_field_changed)
        self.style_strikeout.connect('notify::active', self._on_style_field_changed)
        self.style_spacing.connect('notify::value', self._on_style_field_changed)
        self.style_angle.connect('notify::value', self._on_style_field_changed)
        self.style_scale_x.connect('notify::value', self._on_style_field_changed)
        self.style_scale_y.connect('notify::value', self._on_style_field_changed)
        self.style_outline_width.connect('notify::value', self._on_style_field_changed)
        self.style_shadow.connect('notify::value', self._on_style_field_changed)
        self.style_margin_l.connect('notify::value', self._on_style_field_changed)
        self.style_margin_r.connect('notify::value', self._on_style_field_changed)
        self.style_margin_v.connect('notify::value', self._on_style_field_changed)

        # Semantic inputs for the enumerative fields: the alignment grid is
        # attached here (built in code); the combos are driven by the choice
        # tables, which also represent unknown stored encodings as "(custom)".
        self.alignment_grid = AlignmentGrid()
        self.alignment_grid.set_valign(Gtk.Align.CENTER)
        self.style_alignment.add_suffix(self.alignment_grid)
        self.alignment_grid.connect('value-changed', self._on_style_field_changed)

        self._border_style_choice = ChoiceRow(self.style_border_style, BORDER_STYLE_CHOICES)
        self._encoding_choice = ChoiceRow(self.style_encoding, ENCODING_CHOICES)
        self._border_style_choice.connect_changed(self._on_style_field_changed)
        self._encoding_choice.connect_changed(self._on_style_field_changed)

        # User-editable preview sample text (persisted, shared with the
        # style props editor).
        wire_preview_text(self.preview_text_view, self.preview_label,
                          self.preview_text_reset)

        self._load_style_into_editor()
        self._update_preview()

    @Gtk.Template.Callback()
    def on_cancel_clicked(self, _button):
        self.close()

    # --- Style selection (dropdown) --------------------------------------

    def _set_selected_style_index(self, idx: int) -> None:
        if not (0 <= idx < len(self._styles)):
            return
        self._selected_style_index = idx
        self._updating_style_ui = True
        try:
            self.style_combo.set_selected(idx)
        finally:
            self._updating_style_ui = False

    def _show_error(self, message: str) -> None:
        self.error_banner.set_title(message)
        self.error_banner.set_revealed(True)

    def _clear_error(self) -> None:
        self.error_banner.set_revealed(False)

    def _on_style_selected(self, _row, _pspec) -> None:
        if self._updating_style_ui:
            return
        idx = int(self.style_combo.get_selected())
        if 0 <= idx < len(self._styles):
            self._selected_style_index = idx
            self._clear_error()
            self._load_style_into_editor()

    # --- Editor loading / field changes -----------------------------------

    def _load_style_into_editor(self):
        style = self._styles[self._selected_style_index]
        self._updating_style_ui = True
        try:
            self.style_name.set_text(style.name)
            try:
                font_idx = self._font_families.index(style.fontname)
            except ValueError:
                font_idx = 0
            self.style_font.set_selected(font_idx)
            self.style_fontsize.set_value(style.fontsize)
            self._update_font_warning(style.fontname)
            # Colors
            self._primary_color_btn.set_rgba(self._ass_color_to_rgba(style.primary_color) or Gdk.RGBA(1, 1, 1, 1))
            self._outline_color_btn.set_rgba(self._ass_color_to_rgba(style.outline_color) or Gdk.RGBA(0, 0, 0, 1))
            self._back_color_btn.set_rgba(self._ass_color_to_rgba(style.back_color) or Gdk.RGBA(0.95, 0.95, 0.95, 1))
            self.style_bold.set_active(bool(style.bold))
            self.style_italic.set_active(bool(style.italic))
            self.style_underline.set_active(bool(style.underline))
            self.style_strikeout.set_active(bool(style.strikeout))
            self.style_spacing.set_value(float(style.spacing))
            self.style_angle.set_value(float(style.angle))
            self._secondary_color_btn.set_rgba(self._ass_color_to_rgba(style.secondary_color) or Gdk.RGBA(0, 0, 0, 1))
            self.alignment_grid.set_value(int(style.alignment))
            self._border_style_choice.set_value(int(style.border_style))
            self.style_margin_l.set_value(int(style.margin_l))
            self.style_margin_r.set_value(int(style.margin_r))
            self.style_margin_v.set_value(int(style.margin_v))
            self._encoding_choice.set_value(int(style.encoding))
            self.style_scale_x.set_value(float(style.scale_x))
            self.style_scale_y.set_value(float(style.scale_y))
            self.style_outline_width.set_value(float(style.outline))
            self.style_shadow.set_value(float(style.shadow))
        finally:
            self._updating_style_ui = False

        self._update_preview()

    def _update_font_warning(self, fontname: str) -> None:
        """Show a note when the selected style's font is not installed locally."""
        if self.font_warning is None:
            return
        if is_font_installed(fontname, self._installed_fonts):
            self.font_warning.set_visible(False)
            self.font_warning.set_text("")
        else:
            self.font_warning.set_visible(True)
            self.font_warning.set_text(
                _("Font “%s” is not installed on this system — the "
                  "preview may differ and it will be kept as-is in the file.") % fontname
            )

    def _on_style_field_changed(self, *args):
        if self._updating_style_ui:
            return

        style = self._styles[self._selected_style_index]
        prev_name = style.name

        name = self.style_name.get_text().strip()
        new_name = name or prev_name or "Default"
        style.name = new_name

        font_idx = int(self.style_font.get_selected())
        selected = self.style_font.get_selected_item()
        if selected is not None:
            style.fontname = selected.get_string()
        elif 0 <= font_idx < len(self._font_families):
            style.fontname = self._font_families[font_idx]
        style.fontsize = int(self.style_fontsize.get_value())
        style.bold = bool(self.style_bold.get_active())
        style.italic = bool(self.style_italic.get_active())
        style.underline = bool(self.style_underline.get_active())
        style.strikeout = bool(self.style_strikeout.get_active())
        style.spacing = float(self.style_spacing.get_value())
        style.angle = float(self.style_angle.get_value())
        style.alignment = int(self.alignment_grid.get_value())
        style.border_style = int(self._border_style_choice.get_value())
        style.margin_l = int(self.style_margin_l.get_value())
        style.margin_r = int(self.style_margin_r.get_value())
        style.margin_v = int(self.style_margin_v.get_value())
        style.encoding = int(self._encoding_choice.get_value())
        style.scale_x = float(self.style_scale_x.get_value())
        style.scale_y = float(self.style_scale_y.get_value())
        style.outline = float(self.style_outline_width.get_value())
        style.shadow = float(self.style_shadow.get_value())

        # Keep the dropdown label in sync when the name changes.
        if new_name != prev_name:
            self._updating_style_ui = True
            try:
                self._style_model.splice(self._selected_style_index, 1, [new_name])
            finally:
                self._updating_style_ui = False

        self._clear_error()
        self._update_font_warning(style.fontname)
        self._update_preview()

    def _compute_style_renames(self) -> dict[str, str]:
        """Compute original-to-final style renames once on Apply."""
        renames: dict[str, str] = {}
        for style in self._styles:
            orig_name = self._original_names.get(id(style))
            final_name = (style.name or "").strip()
            if orig_name is not None and final_name and final_name != orig_name:
                renames[orig_name] = final_name
        return renames

    # --- Add / remove ------------------------------------------------------

    @Gtk.Template.Callback()
    def on_add_style(self, _button):
        self._clear_error()
        existing = {s.name for s in self._styles}
        n = len(self._styles) + 1
        name = f"Style{n}"
        while name in existing:
            n += 1
            name = f"Style{n}"
        default_encoding = -1 if any(s.encoding == -1 for s in self._styles) else 1
        new_style = ASSStyle(name=name, encoding=default_encoding)
        self._styles.append(new_style)
        self._style_model.splice(self._style_model.get_n_items(), 0, [new_style.name])
        self._set_selected_style_index(len(self._styles) - 1)
        self._load_style_into_editor()

    @Gtk.Template.Callback()
    def on_duplicate_style(self, _button):
        self._clear_error()
        orig = self._styles[self._selected_style_index]
        existing = {s.name for s in self._styles}
        base = f"{orig.name} Copy"
        name = base
        suffix = 2
        while name in existing:
            name = f"{base} {suffix}"
            suffix += 1
        dup = copy.deepcopy(orig)
        dup.name = name
        self._styles.append(dup)
        self._style_model.splice(self._style_model.get_n_items(), 0, [dup.name])
        self._set_selected_style_index(len(self._styles) - 1)
        self._load_style_into_editor()

    @Gtk.Template.Callback()
    def on_remove_style(self, _button):
        if len(self._styles) <= 1:
            self._show_error(_("At least one style is required"))
            return
        self._clear_error()
        self._confirm_remove_style()

    def _fallback_style_name(self) -> str:
        """Name shown as the removal fallback: prefer a style literally named
        'Default', then any other surviving style — never the removed one."""
        removed = self._styles[self._selected_style_index]
        others = [s for s in self._styles if s is not removed]
        return next((s.name for s in others if s.name == 'Default'),
                    others[0].name if others else 'Default')

    def _confirm_remove_style(self) -> None:
        style = self._styles[self._selected_style_index]
        fallback = self._fallback_style_name()
        dialog = Adw.AlertDialog(
            heading=_("Remove style “%s”?") % style.name,
            body=_("Subtitles that use this style will switch to “%s”. "
                   "You can undo this after applying.") % fallback,
        )
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("remove", _("Remove"))
        dialog.set_response_appearance("remove", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", self._on_remove_response)
        dialog.present(self)

    def _on_remove_response(self, _dialog, response: str) -> None:
        if response != "remove":
            return
        if len(self._styles) <= 1:
            return
        idx = self._selected_style_index
        removed = self._styles.pop(idx)
        self._original_names.pop(id(removed), None)
        self._style_model.splice(idx, 1, [])
        self._set_selected_style_index(max(0, idx - 1))
        self._load_style_into_editor()

    def _on_color_changed(self, which: str) -> None:
        if self._updating_style_ui:
            return
        style = self._styles[self._selected_style_index]
        if which == 'primary':
            style.primary_color = self._rgba_to_ass_color(self._primary_color_btn.get_rgba())
        elif which == 'outline':
            style.outline_color = self._rgba_to_ass_color(self._outline_color_btn.get_rgba())
        elif which == 'back':
            style.back_color = self._rgba_to_ass_color(self._back_color_btn.get_rgba())
        elif which == 'secondary':
            style.secondary_color = self._rgba_to_ass_color(self._secondary_color_btn.get_rgba())
        self._update_preview()

    # --- Colour helpers ----------------------------------------------------

    def _ass_color_to_rgba(self, ass_color: str) -> Gdk.RGBA | None:
        """Parse ASS color string (&HAABBGGRR or &HBBGGRR) to Gdk.RGBA."""
        return ass_color_to_rgba(ass_color)

    def _rgba_to_css(self, rgba: Gdk.RGBA) -> str:
        return rgba_to_css(rgba)

    def _rgba_to_ass_color(self, rgba: Gdk.RGBA) -> str:
        """Convert RGBA to ASS &HAABBGGRR (AA inverted alpha)."""
        return rgba_to_ass_color(rgba)

    # --- Preview -----------------------------------------------------------

    def _cleanup_preview_css(self, *_args) -> None:
        """Remove the display-level preview CSS provider when the dialog closes."""
        provider = getattr(self, "_preview_css_provider", None)
        if provider is not None:
            display = Gdk.Display.get_default()
            if display is not None:
                Gtk.StyleContext.remove_provider_for_display(display, provider)
            self._preview_css_provider = None

    def _update_preview(self) -> None:
        if not hasattr(self, 'preview_label'):
            return
        if getattr(self, '_preview_css_provider', None) is None:
            self._preview_css_provider = Gtk.CssProvider()
            display = Gdk.Display.get_default()
            if display is not None:
                Gtk.StyleContext.add_provider_for_display(
                    display,
                    self._preview_css_provider,
                    Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
                )
        try:
            style = self._styles[self._selected_style_index]
        except IndexError:
            return
        update_ass_preview(self.preview_label, self._preview_css_provider, style)

    # --- Apply -------------------------------------------------------------

    @Gtk.Template.Callback()
    def on_apply(self, _button):
        # Validate names over ALL styles: non-empty, no commas (the Style line
        # is comma-separated, so a comma would corrupt the file), no duplicates.
        names = []
        for s in self._styles:
            name = (s.name or "").strip()
            if not name:
                self._show_error(_("Style names must not be empty"))
                return
            if "," in name:
                self._show_error(
                    _("Style name “%s” must not contain commas") % name)
                return
            names.append(name)
        if len(set(names)) != len(names):
            self._show_error(_("Style names must be unique"))
            return
        self._clear_error()

        # Sanitize every edited style defensively before applying.
        sanitized = [ASSStyle.from_fields(s.to_fields()) for s in self._styles]
        style_renames = self._compute_style_renames()

        cmd = ReplaceASSHeaderCommand(
            self.document,
            metadata=self.document.metadata,
            aegisub_project_garbage=getattr(self.document, 'aegisub_project_garbage', {}),
            styles=sanitized,
            fallback_style='Default',
            style_renames=style_renames,
        )
        self.parent_window.command_manager.execute(cmd)

        # Update per-entry style dropdown options in editor panel
        style_names = [s.name for s in (self.document.styles or [])]
        self.parent_window.editor_panel.set_document_context(self.document.format, style_names)

        self.parent_window.subtitle_list.refresh(preserve_selection=True)
        if hasattr(self.parent_window, "_update_editor_after_change"):
            self.parent_window._update_editor_after_change()
        self.parent_window._update_title()
        self.parent_window._document_mutated()
        self.parent_window._refresh_video_preview()
        self.parent_window._show_toast(_("Updated ASS styles"))

        self.close()


@Gtk.Template(resource_path=template_resource_path('track-selection'))
class TrackSelectionDialog(Adw.Dialog):
    """Dialog for selecting audio and subtitle tracks from a video file."""

    __gtype_name__ = 'GsubTrackSelectionDialog'

    __gsignals__ = {
        "tracks-selected": (GObject.SignalFlags.RUN_FIRST, None, (int, int)),
        # (audio_track_index, subtitle_track_index) - both can be -1 for "none"
    }

    audio_group = Gtk.Template.Child()
    subtitle_group = Gtk.Template.Child()
    extract_group = Gtk.Template.Child()
    extract_row = Gtk.Template.Child()

    def __init__(self, parent, audio_tracks, subtitle_tracks, current_audio=-1, current_subtitle=-1):
        """
        Initialize track selection dialog.

        Args:
            parent: Parent window
            audio_tracks: List of dicts with 'index', 'title', 'language', 'codec'
            subtitle_tracks: List of dicts with 'index', 'title', 'language', 'codec'
            current_audio: Currently selected audio track index
            current_subtitle: Currently selected subtitle track index
        """
        super().__init__()

        self.parent_window = parent

        self.audio_tracks = audio_tracks
        self.subtitle_tracks = subtitle_tracks
        self.selected_audio = current_audio
        self.selected_subtitle = current_subtitle

        self.audio_group.set_description(
            _("Select an audio track (%d available)") % len(audio_tracks)
        )
        self.subtitle_group.set_description(
            _("Select a subtitle track (%d available)") % len(subtitle_tracks)
        )

        # "None / Mute" option for audio
        none_audio_row = Adw.ActionRow()
        none_audio_row.set_title(_("None / Mute"))
        none_audio_row.set_subtitle(_("Disable audio playback"))
        none_audio_check = Gtk.CheckButton()
        none_audio_check.set_active(current_audio == -1)
        none_audio_check.connect("toggled", self._on_audio_track_selected, -1)
        none_audio_row.add_prefix(none_audio_check)
        none_audio_row.set_activatable_widget(none_audio_check)
        self.audio_group.add(none_audio_row)

        # Create radio buttons for audio tracks
        self.audio_check_group = [none_audio_check]
        for i, track in enumerate(audio_tracks):
            row = Adw.ActionRow()
            row.set_use_markup(False)

            # Track dictionaries are produced by libmpv track discovery
            # (see VideoPlayerWidget.get_available_tracks).
            track_index = track.get('index', 0)
            track_title = track.get('title') or (_("Track %d") % track_index)
            track_language = track.get('language')
            track_codec = track.get('codec')

            row.set_title(track_title)

            # Build subtitle with language and codec info
            subtitle_parts = []
            if track_language:
                subtitle_parts.append(track_language)
            if track_codec:
                subtitle_parts.append(track_codec)
            if subtitle_parts:
                row.set_subtitle(", ".join(subtitle_parts))

            # Radio button
            check = Gtk.CheckButton()
            check.set_active(track_index == current_audio)
            check.connect("toggled", self._on_audio_track_selected, track_index)
            check.set_group(none_audio_check)
            self.audio_check_group.append(check)

            row.add_prefix(check)
            row.set_activatable_widget(check)
            self.audio_group.add(row)

        # "None" option for subtitles
        none_row = Adw.ActionRow()
        none_row.set_title(_("None"))
        none_row.set_subtitle(_("No embedded subtitles"))
        none_check = Gtk.CheckButton()
        none_check.set_active(current_subtitle == -1)
        none_check.connect("toggled", self._on_subtitle_track_selected, -1)
        none_row.add_prefix(none_check)
        none_row.set_activatable_widget(none_check)
        self.subtitle_group.add(none_row)

        self.subtitle_check_group = [none_check]

        # Create radio buttons for subtitle tracks
        for i, track in enumerate(subtitle_tracks):
            row = Adw.ActionRow()
            row.set_use_markup(False)

            # Track dictionaries are produced by libmpv track discovery
            # (see VideoPlayerWidget.get_available_tracks).
            track_index = track.get('index', 0)
            track_title = track.get('title') or (_("Track %d") % track_index)
            track_language = track.get('language')
            track_codec = track.get('codec')

            row.set_title(track_title)

            # Build subtitle with language and codec info
            subtitle_parts = []
            if track_language:
                subtitle_parts.append(track_language)
            if track_codec:
                subtitle_parts.append(track_codec)
            if subtitle_parts:
                row.set_subtitle(", ".join(subtitle_parts))

            # Radio button
            check = Gtk.CheckButton()
            check.set_active(track_index == current_subtitle)
            check.connect("toggled", self._on_subtitle_track_selected, track_index)
            check.set_group(none_check)
            self.subtitle_check_group.append(check)

            row.add_prefix(check)
            row.set_activatable_widget(check)
            self.subtitle_group.add(row)

        # The extract switch only makes sense when an embedded subtitle track
        # can be chosen; sync its visibility/sensitivity to the selection.
        self._update_extract_row()

    def _update_extract_row(self):
        """Show the extract switch only when embedded subtitle tracks exist,
        and enable it only while a concrete extractable track is selected."""
        has_subs = bool(self.subtitle_tracks)
        self.extract_group.set_visible(has_subs)
        self.extract_row.set_visible(has_subs)
        selected_track = next(
            (t for t in self.subtitle_tracks if t.get("index", 0) == self.selected_subtitle),
            None,
        )
        extractable = bool(selected_track.get("extractable", True)) if selected_track is not None else False
        can_extract = self.selected_subtitle >= 0 and extractable
        self.extract_row.set_sensitive(can_extract)
        if not can_extract:
            # Extraction is meaningless without an extractable track; keep the
            # switch OFF so the reported state stays consistent.
            self.extract_row.set_active(False)
        if self.selected_subtitle >= 0 and not extractable:
            self.extract_row.set_subtitle(
                _("Bitmap or unsupported subtitle tracks cannot be extracted as text")
            )
        else:
            self.extract_row.set_subtitle(
                _("Extracts the chosen subtitle track into the editor")
            )

    def get_extract_selected(self) -> bool:
        """Whether the user asked to load the selected subtitle track for
        editing (extraction) in addition to applying the track selection."""
        return self.extract_row.get_active()

    def _on_audio_track_selected(self, check_button, track_index):
        """Handle audio track selection."""
        if check_button.get_active():
            self.selected_audio = track_index

    def _on_subtitle_track_selected(self, check_button, track_index):
        """Handle subtitle track selection."""
        if check_button.get_active():
            self.selected_subtitle = track_index
            self._update_extract_row()

    @Gtk.Template.Callback()
    def on_cancel_clicked(self, _button):
        self.close()

    @Gtk.Template.Callback()
    def on_select_clicked(self, _button):
        """Handle select button click."""
        self.emit("tracks-selected", self.selected_audio, self.selected_subtitle)
        self.close()


def _hide_empty_shortcut_labels(root: Gtk.Widget) -> int:
    """Hide Adw.ShortcutLabel placeholders for gesture-only rows (empty accel).

    AdwShortcutsSection only accepts AdwShortcutsItem children, and an item
    with no accelerator renders a dimmed "No Shortcut" placeholder via its
    internal AdwShortcutLabel. Hiding empty ShortcutLabels lets gesture-only
    rows present their title and readable subtitle cleanly without raw X11
    keysyms or "No Shortcut" badges.
    """
    hidden = 0

    def walk(widget):
        nonlocal hidden
        if isinstance(widget, Adw.ShortcutLabel) and not widget.get_accelerator():
            widget.set_disabled_text("")
            widget.set_visible(False)
            hidden += 1
        child = widget.get_first_child()
        while child is not None:
            walk(child)
            child = child.get_next_sibling()

    walk(root)
    return hidden


def _find_search_entry(root: Gtk.Widget) -> Gtk.SearchEntry | None:
    """Return the first Gtk.SearchEntry descendant under *root*, or None."""
    if isinstance(root, Gtk.SearchEntry):
        return root
    child = root.get_first_child()
    while child is not None:
        found = _find_search_entry(child)
        if found is not None:
            return found
        child = child.get_next_sibling()
    return None


# The shortcut list itself lives in gsub.shortcuts (the single
# source of truth shared with the accel registration in the main window).
# Accelerators use GTK accelerator syntax (see gtk_accelerator_parse), which
# AdwShortcutsItem renders with proper Adwaita keycaps.
def build_shortcuts_dialog() -> Adw.ShortcutsDialog:
    """Build a keyboard shortcuts dialog using libadwaita's AdwShortcutsDialog.

    Sections and items come from the shared shortcut table in
    gsub.shortcuts, so the dialog always matches the accels
    registered by the main window.

    AdwShortcutsDialog is a final type and cannot be subclassed, so the dialog
    is constructed directly and populated with sections and items. This follows
    the Adwaita design (GNOME 49 / libadwaita 1.8+): proper keycap rendering
    via AdwShortcutLabel and an integrated search field.
    """
    dialog = Adw.ShortcutsDialog(title=_("Keyboard Shortcuts"))

    for section_title in SECTION_ORDER:
        shortcuts = entries_for_section(section_title)
        if not shortcuts:
            continue
        section = Adw.ShortcutsSection(title=_(section_title))
        for shortcut in shortcuts:
            # AdwShortcutsItem renders multiple accels separated by spaces
            # (alternatives). Gesture-only rows omit ``accelerator`` and carry
            # their human-readable gesture in ``subtitle``; their empty
            # AdwShortcutLabel placeholder is hidden once mapped.
            kwargs = {"title": _(shortcut.title)}
            if shortcut.accels:
                kwargs["accelerator"] = " ".join(shortcut.accels)
            if shortcut.gesture:
                kwargs["subtitle"] = _(shortcut.gesture)
            section.add(Adw.ShortcutsItem(**kwargs))
        dialog.add(section)

    search_wired = [False]

    def on_map_after(dlg):
        _hide_empty_shortcut_labels(dlg)
        if not search_wired[0]:
            search_entry = _find_search_entry(dlg)
            if search_entry is not None:
                search_wired[0] = True
                search_entry.connect(
                    "search-changed",
                    lambda _entry: GLib.idle_add(
                        lambda: (_hide_empty_shortcut_labels(dlg), False)[1]
                    ),
                )

    dialog.connect_after("map", on_map_after)
    return dialog
