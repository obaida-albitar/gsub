"""
Batch operations panel for applying changes to multiple subtitle files.
"""

from contextlib import contextmanager
import math
from typing import Optional

import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')

from gi.repository import Gtk, Adw, GObject  # noqa: E402

from gsub.models import SubtitleFormat  # noqa: E402
from gsub.resources import get_translator, template_resource_path  # noqa: E402
from gsub.widgets.style_props_editor import GsubStylePropsEditor  # noqa: E402

_ = get_translator()

_TARGET_FORMAT_CHOICES: tuple[tuple[Optional[SubtitleFormat], str], ...] = (
    (None, _('Keep Original')),
    (SubtitleFormat.SRT, 'SRT (.srt)'),
    (SubtitleFormat.ASS, 'ASS (.ass)'),
    (SubtitleFormat.SSA, 'SSA (.ssa)'),
    (SubtitleFormat.VTT, 'WebVTT (.vtt)'),
)


@Gtk.Template(resource_path=template_resource_path('batch-operations-panel'))
class BatchOperationsPanel(Adw.Bin):
    """
    Panel with controls for batch operations:
    - Time shift (offset in ms)
    - Target format conversion (SRT / ASS / SSA / WebVTT)
    - Batch Find & Replace trigger
    - Batch Translate trigger
    - Resolution (PlayResX/PlayResY for ASS)
    - Batch style assignment (ASS/SSA)
    - Style properties (font size, font, colours, layout for ASS styles)
    """

    __gtype_name__ = 'GsubBatchOperationsPanel'

    __gsignals__ = {
        'operations-changed': (GObject.SignalFlags.RUN_FIRST, None, ()),
        'find-replace-requested': (GObject.SignalFlags.RUN_FIRST, None, ()),
        'translate-requested': (GObject.SignalFlags.RUN_FIRST, None, ()),
    }

    groups_box = Gtk.Template.Child()
    offset_row = Gtk.Template.Child()
    presets_box = Gtk.Template.Child()
    convert_group = Gtk.Template.Child()
    target_format_row = Gtk.Template.Child()
    find_replace_group = Gtk.Template.Child()
    find_replace_row = Gtk.Template.Child()
    translate_group = Gtk.Template.Child()
    translate_row = Gtk.Template.Child()
    resolution_group = Gtk.Template.Child()
    res_enable_row = Gtk.Template.Child()
    res_enable_switch = Gtk.Template.Child()
    res_width_row = Gtk.Template.Child()
    res_height_row = Gtk.Template.Child()
    assign_style_group = Gtk.Template.Child()
    assign_style_row = Gtk.Template.Child()
    action_box = Gtk.Template.Child()

    def __init__(self):
        super().__init__()

        self._assign_style_options: list[str] = []
        self._updating_assign = False
        self._loading_resolution_depth = 0
        self._last_time_shift_ms = 0

        self.target_format_row.set_model(
            Gtk.StringList.new([label for _fmt, label in _TARGET_FORMAT_CHOICES])
        )
        self.set_assign_style_options([])

        self.style_props = GsubStylePropsEditor()
        self.style_props.connect('changed', lambda *a: self.emit('operations-changed'))
        self.groups_box.append(self.style_props)

        self.res_enable_row.set_activatable_widget(self.res_enable_switch)
        with self._resolution_loading_guard():
            if int(self.res_width_row.get_value()) == 0:
                self.res_width_row.set_value(1920)
            if int(self.res_height_row.get_value()) == 0:
                self.res_height_row.set_value(1080)

        self._build_presets()
        self._connect_signals()

    @contextmanager
    def _resolution_loading_guard(self):
        self._loading_resolution_depth += 1
        try:
            yield
        finally:
            self._loading_resolution_depth = max(0, self._loading_resolution_depth - 1)

    @property
    def _loading_resolution(self) -> bool:
        return self._loading_resolution_depth > 0

    @staticmethod
    def _parse_spin_text(row: Adw.SpinRow) -> Optional[float]:
        """Parse a SpinRow's editable text as a finite float, or None."""
        text = (row.get_text() or "").strip()
        if not text:
            return None
        try:
            parsed = float(text)
        except ValueError:
            return None
        return parsed if math.isfinite(parsed) else None

    def set_ass_tools_visible(self, visible):
        visible = bool(visible)
        changed = (
            self.resolution_group.get_visible() != visible
            or self.assign_style_group.get_visible() != visible
            or self.style_props.get_visible() != visible
        )
        self.resolution_group.set_visible(visible)
        self.assign_style_group.set_visible(visible)
        self.style_props.set_visible(visible)
        if not visible:
            if self.res_enable_switch.get_active():
                self.res_enable_switch.set_active(False)
            if int(self.assign_style_row.get_selected()) != 0:
                self.assign_style_row.set_selected(0)
            self.style_props.reset()
        if changed:
            self.emit('operations-changed')

    def _build_presets(self):
        """Populate the quick time-shift preset buttons (built in a loop)."""
        for label, value in [("-5s", -5000), ("-1s", -1000), ("-100ms", -100),
                              ("+100ms", 100), ("+1s", 1000), ("+5s", 5000)]:
            button = Gtk.Button(label=label)
            if value > 0:
                button.add_css_class("suggested-action")
            button.connect('clicked', lambda b, v=value: self.offset_row.set_value(
                self.get_time_shift_ms() + v
            ))
            self.presets_box.append(button)

    def _connect_signals(self):
        self.offset_row.connect('notify::value', self._on_offset_changed)
        self.offset_row.connect('changed', self._on_offset_changed)
        self.target_format_row.connect('notify::selected', lambda *a: self.emit('operations-changed'))
        self.res_width_row.connect('notify::value', self._on_res_value_changed)
        self.res_height_row.connect('notify::value', self._on_res_value_changed)
        self.res_width_row.connect('changed', self._on_res_text_changed)
        self.res_height_row.connect('changed', self._on_res_text_changed)
        self.res_enable_switch.connect('toggled', self._on_res_enable_toggled)
        self.assign_style_row.connect('notify::selected', self._on_assign_style_selected)
        self.translate_row.connect('activated', lambda *_: self.emit('translate-requested'))

    def _on_offset_changed(self, *_args):
        current = self.get_time_shift_ms()
        if current != self._last_time_shift_ms:
            self._last_time_shift_ms = current
            self.emit('operations-changed')

    def _on_res_value_changed(self, *_args):
        if self._loading_resolution:
            return
        if not self.res_enable_switch.get_active():
            self.res_enable_switch.set_active(True)
            return
        self.emit('operations-changed')

    def _on_res_text_changed(self, row: Adw.SpinRow):
        if self._loading_resolution:
            return
        parsed = self._parse_spin_text(row)
        if parsed is None:
            return
        if abs(parsed - float(row.get_value())) > 1e-9:
            if not self.res_enable_switch.get_active():
                self.res_enable_switch.set_active(True)

    def set_resolution_defaults(self, width: int, height: int) -> None:
        """Prefill resolution SpinRows without ticking Change Resolution."""
        with self._resolution_loading_guard():
            self.res_width_row.set_value(int(width))
            self.res_height_row.set_value(int(height))

    def flush_pending_edits(self) -> None:
        """Commit pending typed values in numeric SpinRows before applying."""
        if self._parse_spin_text(self.offset_row) is not None:
            self.offset_row.update()
        with self._resolution_loading_guard():
            for row in (self.res_width_row, self.res_height_row):
                if self._parse_spin_text(row) is not None:
                    row.update()
        self.style_props.flush_pending_edits()

    def _on_assign_style_selected(self, *_args):
        if not self._updating_assign:
            self.emit('operations-changed')

    @Gtk.Template.Callback()
    def on_find_replace_activated(self, _row):
        self.emit('find-replace-requested')

    def set_assign_style_options(self, style_names: list[str]) -> None:
        """Populate the Assign Style dropdown while preserving valid selection."""
        current = self.get_assign_style()
        names = [name for name in style_names if name]
        self._assign_style_options = names
        self._updating_assign = True
        try:
            items = [_('Keep Current')] + names
            self.assign_style_row.set_model(Gtk.StringList.new(items))
            if current and current in names:
                self.assign_style_row.set_selected(names.index(current) + 1)
            else:
                self.assign_style_row.set_selected(0)
            self.assign_style_row.set_sensitive(bool(names))
        finally:
            self._updating_assign = False

    def set_style_props_styles(self, styles: list):
        """Feed the style properties editor the shared ASS style definitions.

        The editor's targets are limited to the shared style names (styles
        present in every loaded ASS/SSA file); the style objects provide row
        defaults and the preview base.
        """
        styles_list = styles or []
        self.style_props.set_styles(styles_list)
        self.set_assign_style_options([s.name for s in styles_list if getattr(s, 'name', None)])

    def _on_res_enable_toggled(self, switch):
        if not self._loading_resolution:
            self.emit('operations-changed')

    def get_target_format(self) -> Optional[SubtitleFormat]:
        """Return the selected target format, or ``None`` to keep original."""
        idx = int(self.target_format_row.get_selected())
        if 0 <= idx < len(_TARGET_FORMAT_CHOICES):
            return _TARGET_FORMAT_CHOICES[idx][0]
        return None

    def get_assign_style(self) -> Optional[str]:
        """Return the selected style name to assign to all cues, or ``None``."""
        if not self.assign_style_group.get_visible():
            return None
        idx = int(self.assign_style_row.get_selected())
        if idx > 0 and idx - 1 < len(self._assign_style_options):
            return self._assign_style_options[idx - 1]
        return None

    def get_time_shift_ms(self) -> int:
        """Return the time shift offset in ms, including uncommitted typed text."""
        parsed = self._parse_spin_text(self.offset_row)
        if parsed is not None:
            adj = self.offset_row.get_adjustment()
            if adj is not None:
                parsed = max(adj.get_lower(), min(adj.get_upper(), parsed))
            return int(round(parsed))
        return int(self.offset_row.get_value())

    def has_time_shift(self) -> bool:
        """Check if a non-zero time shift offset is set."""
        return self.get_time_shift_ms() != 0

    def has_target_format_change(self) -> bool:
        """Check if a target format conversion is selected."""
        return self.get_target_format() is not None

    def has_assign_style_change(self) -> bool:
        """Check if a batch cue style assignment is selected."""
        return self.get_assign_style() is not None

    def has_resolution_change(self) -> bool:
        """Check if a resolution change is enabled and set."""
        if not self.resolution_group.get_visible():
            return False
        return bool(self.res_enable_switch.get_active()
                    and int(self.res_width_row.get_value()) > 0
                    and int(self.res_height_row.get_value()) > 0)

    def has_style_props_change(self) -> bool:
        """Check if style property editing is configured (target + properties)."""
        if not self.style_props.get_visible():
            return False
        return self.style_props.has_changes()

    def has_any_operation(self) -> bool:
        """Check if any operation is configured."""
        return (self.has_time_shift()
                or self.has_target_format_change()
                or self.has_resolution_change()
                or self.has_assign_style_change()
                or self.has_style_props_change())

    def get_summary(self) -> list[str]:
        """Get a human-readable summary of configured operations."""
        lines = []
        if self.has_time_shift():
            offset = self.get_time_shift_ms()
            sign = "+" if offset >= 0 else ""
            lines.append(f"Time shift: {sign}{offset}ms")
        target_fmt = self.get_target_format()
        if target_fmt is not None:
            lines.append(f"Convert format: {target_fmt.value.upper()}")
        if self.has_resolution_change():
            w = int(self.res_width_row.get_value())
            h = int(self.res_height_row.get_value())
            lines.append(f"Resolution: {w}x{h}")
        assign_style = self.get_assign_style()
        if assign_style is not None:
            lines.append(f"Assign style: {assign_style}")
        if self.has_style_props_change():
            labels = self.style_props.property_labels()
            shown = ', '.join(labels[:4]) + ('…' if len(labels) > 4 else '')
            n = len(self.style_props.get_target_styles())
            lines.append(f"Style properties: {shown} on {n} style{'s' if n != 1 else ''}")
        return lines

    def reset(self):
        """Reset all operations to defaults."""
        self.offset_row.set_value(0)
        if self.offset_row.get_text() != "0":
            self.offset_row.set_text("0")
        self._last_time_shift_ms = 0
        self.target_format_row.set_selected(0)
        with self._resolution_loading_guard():
            self.res_enable_switch.set_active(False)
            self.res_width_row.set_value(1920)
            self.res_height_row.set_value(1080)
        self.assign_style_row.set_selected(0)
        self.style_props.reset()
        self.emit('operations-changed')
