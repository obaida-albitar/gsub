"""
Visual editor rows for an ASS override-tag block.

The editor panel splits a dialogue line into its LEADING ``{...}`` block and
the remaining text. This module owns the rows that let the user edit that
leading block through proper widgets (spin rows, switches, colour buttons,
a font dropdown), one row per tag instance in original order. Unknown or
complex tags (``\\t(...)``, ``\\clip``, karaoke, drawings...) fall back to a
raw-text entry row.

:class:`TagEditorRows` is format-agnostic about where the rows live: it is
given a container — an :class:`Adw.ExpanderRow` (the editor panel's
Formatting section, per-line group expanders) or an
:class:`Adw.PreferencesGroup` (the inline-tag dialog) — and exposes

- ``load_body(body)`` — rebuild the rows from a block body (no signals),
- ``get_block()`` — the re-serialized ``{...}`` block (or None when empty),
- the ``changed`` signal — emitted whenever the user edits any row.

Round-trip safety: untouched tags re-emit their original raw bytes, so
loading a line and changing nothing reproduces it exactly.
"""

import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
gi.require_version('PangoCairo', '1.0')

from gi.repository import Adw, Gdk, Gio, GObject, Gtk, PangoCairo  # noqa: E402

from gsub.parsers.ass_tags import (  # noqa: E402
    OverrideTag,
    parse_override_block,
    parse_tag_segment,
    serialize_override_tags,
)
from gsub.resources import get_translator  # noqa: E402
from gsub.utils import merge_font_families  # noqa: E402
from gsub.widgets.style_props_editor import ass_color_to_rgba  # noqa: E402
from gsub.widgets.style_widgets import AlignmentGrid  # noqa: E402

_ = get_translator()


def N_(s: str) -> str:
    """Mark a string literal for gettext extraction without translating yet."""
    return s


# One row per tag; labels follow the ASS naming for the colour slots.
COLOR_TAG_TITLES = {
    'c': N_('Colour'),
    '1c': N_('Primary (1c)'),
    '2c': N_('Secondary (2c)'),
    '3c': N_('Outline (3c)'),
    '4c': N_('Shadow (4c)'),
}

ALPHA_TAG_TITLES = {
    'alpha': N_('Alpha'),
    '1a': N_('Primary Alpha (1a)'),
    '2a': N_('Secondary Alpha (2a)'),
    '3a': N_('Outline Alpha (3a)'),
    '4a': N_('Shadow Alpha (4a)'),
}

SWITCH_TAG_TITLES = {
    'b': N_('Bold'),
    'i': N_('Italic'),
    'u': N_('Underline'),
    's': N_('Strikeout'),
}

# name -> (title, lower, upper, digits)
SPIN_TAG_SPECS = {
    'fs': (N_('Size'), 1, 300, 0),
    'blur': (N_('Blur'), 0, 20, 1),
    'bord': (N_('Border Width'), 0, 20, 1),
    'shad': (N_('Shadow Depth'), 0, 20, 1),
    'fsp': (N_('Letter Spacing'), -100, 100, 1),
    'fscx': (N_('Scale X'), 0, 1000, 1),
    'fscy': (N_('Scale Y'), 0, 1000, 1),
    'frz': (N_('Rotation Z'), -360, 360, 1),
    'frx': (N_('Rotation X'), -360, 360, 1),
    'fry': (N_('Rotation Y'), -360, 360, 1),
}

# Add-tag menu: (action name, label, default raw tag).
ADDABLE_TAGS = (
    ('bold', N_('Bold'), '\\b1'),
    ('italic', N_('Italic'), '\\i1'),
    ('underline', N_('Underline'), '\\u1'),
    ('strikeout', N_('Strikeout'), '\\s1'),
    ('font', N_('Font'), '\\fnArial'),
    ('size', N_('Size'), '\\fs48'),
    ('alignment', N_('Alignment (\\an)'), '\\an5'),
    ('primary-color', N_('Primary Colour'), '\\c&HFFFFFF&'),
    ('secondary-color', N_('Secondary Colour (\\2c)'), '\\2c&H0000FF&'),
    ('outline-color', N_('Outline Colour'), '\\3c&H000000&'),
    ('shadow-color', N_('Shadow Colour'), '\\4c&H000000&'),
    ('alpha', N_('Alpha (\\alpha)'), '\\alpha&H00&'),
    ('alpha-1a', N_('Primary Alpha (\\1a)'), '\\1a&H00&'),
    ('alpha-2a', N_('Secondary Alpha (\\2a)'), '\\2a&H00&'),
    ('alpha-3a', N_('Outline Alpha (\\3a)'), '\\3a&H00&'),
    ('alpha-4a', N_('Shadow Alpha (\\4a)'), '\\4a&H00&'),
    ('position', N_('Position'), '\\pos(10,50)'),
    ('move', N_('Move (\\move)'), '\\move(0,0,100,100)'),
    ('origin', N_('Origin (\\org)'), '\\org(0,0)'),
    ('scale-x', N_('Scale X (\\fscx)'), '\\fscx100'),
    ('scale-y', N_('Scale Y (\\fscy)'), '\\fscy100'),
    ('rot-z', N_('Rotation Z (\\frz)'), '\\frz0'),
    ('rot-x', N_('Rotation X (\\frx)'), '\\frx0'),
    ('rot-y', N_('Rotation Y (\\fry)'), '\\fry0'),
    ('blur', N_('Blur'), '\\blur1'),
    ('border-width', N_('Border Width'), '\\bord2'),
    ('shadow-depth', N_('Shadow Depth'), '\\shad2'),
    ('fade', N_('Fade (\\fad)'), '\\fad(200,200)'),
    ('fade-complex', N_('Complex Fade (\\fade)'), '\\fade(255,0,255,0,200,400,600)'),
    ('clip', N_('Clip (\\clip)'), '\\clip(0,0,100,100)'),
    ('iclip', N_('Inverse Clip (\\iclip)'), '\\iclip(0,0,100,100)'),
    ('reset', N_('Reset Style (\\r)'), '\\r'),
    ('custom', N_('Custom Tag…'), '\\'),
)

_POS_RANGE = (0, 4096)
_FAD_RANGE = (0, 60000)

_installed_fonts_cache = None


def _installed_fonts() -> list:
    """Sorted font family names, cached after the first query."""
    global _installed_fonts_cache
    if _installed_fonts_cache is None:
        _installed_fonts_cache = sorted(
            f.get_name() for f in PangoCairo.FontMap.get_default().list_families()
        )
    return _installed_fonts_cache


def _parse_float(value, default=0.0) -> float:
    """float() that tolerates ASS-style ".1" arguments; default on failure."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _format_number(value: float) -> str:
    """Compact numeric tag argument ("0.1", "48", "-3.5")."""
    return f'{value:g}'


def _is_paren_form(piece: OverrideTag) -> bool:
    """Whether the tag was written in the ``\\name(args)`` form."""
    return '(' in piece.raw and piece.raw.endswith(')')


def _normalize_color_arg(arg: str) -> str:
    """Tolerate bare ``BBGGRR`` colour args by adding the ``&H`` prefix."""
    arg = (arg or '').strip()
    if arg and not arg.startswith('&'):
        return '&H' + arg
    return arg


def _parse_alpha_arg(arg: str) -> int:
    """Parse an ASS alpha argument (e.g. ``&H80&``, ``&H80``, ``128``) to 0..255."""
    s = (arg or '').strip()
    if not s:
        return 0
    upper = s.upper()
    if upper.startswith('&H'):
        hex_part = upper[2:].rstrip('&')
        try:
            return max(0, min(255, int(hex_part, 16)))
        except ValueError:
            return 0
    try:
        return max(0, min(255, int(round(float(s)))))
    except ValueError:
        return 0


def _rgba_to_inline_ass_color(rgba: Gdk.RGBA) -> str:
    """Convert RGBA to 24-bit ASS inline override colour ``&HBBGGRR&``."""
    rr = max(0, min(255, int(round(rgba.red * 255))))
    gg = max(0, min(255, int(round(rgba.green * 255))))
    bb = max(0, min(255, int(round(rgba.blue * 255))))
    return f'&H{bb:02X}{gg:02X}{rr:02X}&'


def _is_reset_tag(piece: OverrideTag) -> bool:
    """Whether a structured tag carries no argument (ASS reset-to-style-default)."""
    return not piece.args or (len(piece.args) == 1 and not piece.args[0].strip())


def _valid_raw_tag(text: str) -> bool:
    """Minimal validation for a raw tag edited in an entry row.

    Must start with a backslash and keep parentheses balanced; braces never
    occur inside a single tag's raw form.
    """
    if not text.startswith('\\') or len(text) < 2:
        return False
    if '{' in text or '}' in text:
        return False
    return text.count('(') == text.count(')')


class TagEditorRows(GObject.Object):
    """Builds and manages Adw rows editing one override block's tags."""

    __gtype_name__ = 'GsubTagEditorRows'

    __gsignals__ = {
        'changed': (GObject.SignalFlags.RUN_FIRST, None, ()),
        'row-added': (GObject.SignalFlags.RUN_FIRST, None, ()),
    }

    def __init__(self, container):
        super().__init__()
        # Adw.ExpanderRow (rows via add_row) or Adw.PreferencesGroup (rows
        # via add); both remove rows with remove().
        self._container = container
        # Ordered pieces (tags and opaque content) of the block body.
        self._pieces: list[OverrideTag] = []
        self._rows: list[Adw.PreferencesRow] = []
        self._updating = False
        # An originally empty block "{}" round-trips as "{}" until edited.
        self._empty_block = False

    # --- Public API ----------------------------------------------------------

    def load_body(self, body):
        """Rebuild the rows from a block body (without braces), or clear.

        Never emits ``changed``; callers use this while loading an entry.
        """
        self._updating = True
        try:
            for row in self._rows:
                self._remove_row(row)
            self._rows = []
            self._pieces = parse_override_block(body) if body else []
            self._empty_block = body is not None and body == ''
            for piece in self._pieces:
                row = self._build_row(piece)
                if row is not None:
                    self._add_row(row)
                    self._rows.append(row)
        finally:
            self._updating = False

    def get_block(self):
        """The serialized ``{...}`` block, or None when there is none."""
        body = serialize_override_tags(self._pieces)
        if not body and not self._empty_block:
            return None
        return '{' + body + '}'

    def get_tag_count(self) -> int:
        """Number of real tags (opaque block content is not counted)."""
        return sum(1 for piece in self._pieces if piece.name)

    def get_rows(self) -> list:
        """The currently built rows, in block order (for tests/inspection)."""
        return list(self._rows)

    def add_tag(self, raw: str):
        """Append a tag given in raw form (e.g. ``\\\\b1``) and emit changed."""
        if raw == '\\':
            self.add_custom_tag(raw)
            return
        tag = parse_tag_segment(raw[1:] if raw.startswith('\\') else raw)
        if tag is None:
            return
        self._pieces.append(tag)
        row = self._build_row(tag)
        if row is not None:
            self._add_row(row)
            self._rows.append(row)
            if not self._updating:
                self.emit('row-added')
        self._emit_changed()

    def add_custom_tag(self, initial: str = '\\'):
        """Append a raw editable custom tag row and focus it for typing."""
        is_valid = _valid_raw_tag(initial)
        piece = OverrideTag(
            name='',
            args=[],
            raw=initial if is_valid else '',
            block_index=0,
        )
        if is_valid:
            reparsed = parse_tag_segment(initial[1:])
            if reparsed is not None:
                piece.name = reparsed.name
                piece.args = reparsed.args
        self._pieces.append(piece)
        row = self._build_raw_row(piece, display_text=initial)
        self._add_row(row)
        self._rows.append(row)
        if not self._updating:
            self.emit('row-added')
        row.grab_focus()
        if is_valid:
            self._emit_changed()

    def setup_add_button(self, button: Gtk.MenuButton):
        """Turn ``button`` into the add-tag menu opener."""
        button.set_focus_on_click(False)
        child = button.get_first_child()
        if child is not None:
            child.set_focus_on_click(False)
        actions = Gio.SimpleActionGroup()
        menu = Gio.Menu()
        for name, label, raw in ADDABLE_TAGS:
            action = Gio.SimpleAction.new(name, None)
            if name == 'custom':
                action.connect('activate', self._on_add_custom_activated)
            else:
                action.connect('activate', self._on_add_activated, raw)
            actions.add_action(action)
            menu.append(_(label), f'tag-add.{name}')
        button.insert_action_group('tag-add', actions)
        button.set_popover(Gtk.PopoverMenu.new_from_model(menu))

    # --- Internals ------------------------------------------------------------

    def _on_add_activated(self, action, parameter, raw):
        self.add_tag(raw)

    def _on_add_custom_activated(self, action, parameter):
        self.add_custom_tag('\\')

    def _add_row(self, row) -> None:
        """Add a row to the container (add_row vs add, per container type)."""
        if isinstance(self._container, Adw.ExpanderRow):
            self._container.add_row(row)
        else:
            self._container.add(row)

    def _remove_row(self, row) -> None:
        """Remove a row from the container (both types use remove)."""
        self._container.remove(row)

    def _emit_changed(self):
        if self._updating:
            return
        self._empty_block = False
        self.emit('changed')

    def _set_piece_value(self, piece: OverrideTag, value: str, paren: bool):
        """Rewrite a piece's args/raw, keeping the parsed spelling form."""
        piece.args = [value]
        if paren:
            piece.raw = '\\' + piece.name + '(' + value + ')'
        else:
            piece.raw = '\\' + piece.name + value

    def _make_remove_button(self, piece, row) -> Gtk.Button:
        def on_clicked(_button):
            if self._updating:
                return
            self._remove_row(row)
            self._rows.remove(row)
            self._pieces.remove(piece)
            self._emit_changed()

        button = Gtk.Button(icon_name='user-trash-symbolic',
                            valign=Gtk.Align.CENTER,
                            tooltip_text=_('Remove tag'))
        button.add_css_class('flat')
        button.connect('clicked', on_clicked)
        return button

    def _build_row(self, piece: OverrideTag):
        """Build the editing row for ``piece`` (None for invisible pieces)."""
        name = piece.name
        if not name:
            # Opaque block content: only tag-like pieces (starting with a
            # backslash) get an editable raw row; pure comment text stays
            # invisible but is preserved by serialization.
            if not piece.raw.startswith('\\'):
                return None
            return self._build_raw_row(piece)
        if name in COLOR_TAG_TITLES:
            if _is_reset_tag(piece):
                return self._build_reset_row(piece, COLOR_TAG_TITLES[name])
            return self._build_color_row(piece)
        if name in ALPHA_TAG_TITLES:
            if _is_reset_tag(piece):
                return self._build_reset_row(piece, ALPHA_TAG_TITLES[name])
            return self._build_alpha_row(piece)
        if name in SWITCH_TAG_TITLES:
            return self._build_switch_row(piece)
        if name == 'fn':
            if _is_reset_tag(piece):
                return self._build_reset_row(piece, N_('Font'))
            return self._build_font_row(piece)
        if name == 'an':
            return self._build_alignment_row(piece)
        if name == 'pos':
            return self._build_pos_row(piece)
        if name == 'fad':
            return self._build_fad_row(piece)
        if name == 'move':
            return self._build_move_row(piece)
        if name in SPIN_TAG_SPECS:
            if _is_reset_tag(piece):
                return self._build_reset_row(piece, SPIN_TAG_SPECS[name][0])
            return self._build_spin_row(piece)
        return self._build_raw_row(piece)

    # --- Row builders -----------------------------------------------------------

    def _build_reset_row(self, piece: OverrideTag, title_label: str) -> Adw.ActionRow:
        row = Adw.ActionRow(
            title=_('Reset %s') % _(title_label),
            subtitle='\\' + piece.name,
        )
        label = Gtk.Label(label=_('Style default'), valign=Gtk.Align.CENTER)
        label.add_css_class('dim-label')
        row.add_suffix(label)
        row.add_suffix(self._make_remove_button(piece, row))
        return row

    def _build_multi_spin_row(
        self,
        piece: OverrideTag,
        title: str,
        subtitle: str,
        fields: list[tuple[str, float, float, float, float, float]],
        width_chars: int,
        on_change,
    ) -> Adw.PreferencesRow:
        """Build a stacked PreferencesRow with a header and 2-column spin grid."""
        row = Adw.PreferencesRow(title=title, activatable=False)

        outer = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=8,
            margin_start=12,
            margin_end=12,
            margin_top=8,
            margin_bottom=10,
        )

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        title_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=2,
            hexpand=True,
            valign=Gtk.Align.CENTER,
        )
        title_label = Gtk.Label(label=title, xalign=0)
        title_label.add_css_class('title')
        subtitle_label = Gtk.Label(label=subtitle, xalign=0)
        subtitle_label.add_css_class('subtitle')
        subtitle_label.add_css_class('dim-label')
        title_box.append(title_label)
        title_box.append(subtitle_label)
        header.append(title_box)
        header.append(self._make_remove_button(piece, row))
        outer.append(header)

        grid = Gtk.Grid(
            row_spacing=6,
            column_spacing=8,
            column_homogeneous=True,
        )
        spins: list[Gtk.SpinButton] = []
        for idx, (label, value, lower, upper, step, page) in enumerate(fields):
            cell = Gtk.Box(
                orientation=Gtk.Orientation.HORIZONTAL,
                spacing=4,
                hexpand=True,
            )
            field_label = Gtk.Label(label=label, xalign=0)
            field_label.add_css_class('dim-label')
            spin = Gtk.SpinButton(
                adjustment=Gtk.Adjustment(
                    value=min(max(value, lower), upper),
                    lower=lower,
                    upper=upper,
                    step_increment=step,
                    page_increment=page,
                    page_size=0,
                ),
                numeric=True,
                hexpand=True,
            )
            spin.set_width_chars(width_chars)
            spins.append(spin)
            cell.append(field_label)
            cell.append(spin)
            grid.attach(cell, idx % 2, idx // 2, 1, 1)

        def on_value_changed(spin):
            if self._updating:
                return
            index = spins.index(spin)
            on_change(index, spin.get_value())

        for spin in spins:
            spin.connect('value-changed', on_value_changed)

        outer.append(grid)
        row.set_child(outer)
        return row

    def _build_spin_row(self, piece: OverrideTag) -> Adw.SpinRow:
        title, lower, upper, digits = SPIN_TAG_SPECS[piece.name]
        value = _parse_float(piece.args[0] if piece.args else None, lower)
        paren = _is_paren_form(piece)
        row = Adw.SpinRow(
            title=_(title),
            subtitle='\\' + piece.name,
            adjustment=Gtk.Adjustment(
                value=min(max(value, lower), upper),
                lower=lower,
                upper=upper,
                step_increment=1 if digits == 0 else 0.1,
                page_increment=10 if digits == 0 else 1,
                page_size=0,
            ),
            digits=digits,
        )
        row.set_numeric(True)

        def on_value_changed(spin_row, _pspec):
            if self._updating:
                return
            self._set_piece_value(piece, _format_number(spin_row.get_value()), paren)
            self._emit_changed()

        row.connect('notify::value', on_value_changed)
        row.add_suffix(self._make_remove_button(piece, row))
        return row

    def _build_switch_row(self, piece: OverrideTag) -> Adw.SwitchRow:
        paren = _is_paren_form(piece)
        row = Adw.SwitchRow(title=_(SWITCH_TAG_TITLES[piece.name]),
                            subtitle='\\' + piece.name)
        row.set_active(bool(piece.args) and piece.args[0] not in ('0', '', 'false'))

        def on_active_changed(switch_row, _pspec):
            if self._updating:
                return
            self._set_piece_value(piece, '1' if switch_row.get_active() else '0', paren)
            self._emit_changed()

        row.connect('notify::active', on_active_changed)
        row.add_suffix(self._make_remove_button(piece, row))
        return row

    def _build_color_row(self, piece: OverrideTag) -> Adw.ActionRow:
        paren = _is_paren_form(piece)
        arg = _normalize_color_arg(piece.args[0] if piece.args else '')
        rgba = ass_color_to_rgba(arg)
        if rgba is None:
            rgba = Gdk.RGBA(0, 0, 0, 1)
        else:
            rgba.alpha = 1.0
        row = Adw.ActionRow(title=_(COLOR_TAG_TITLES[piece.name]),
                            subtitle='\\' + piece.name)

        button = Gtk.ColorDialogButton(valign=Gtk.Align.CENTER,
                                       dialog=Gtk.ColorDialog(with_alpha=False))
        button.set_rgba(rgba)
        row.add_suffix(button)

        def on_rgba_changed(color_button, _pspec):
            if self._updating:
                return
            # ASS inline \c/\1c–\4c tags are 24-bit &HBBGGRR& (alpha uses \alpha/\1a–\4a).
            self._set_piece_value(
                piece, _rgba_to_inline_ass_color(color_button.get_rgba()), paren
            )
            self._emit_changed()

        button.connect('notify::rgba', on_rgba_changed)
        row.add_suffix(self._make_remove_button(piece, row))
        return row

    def _build_font_row(self, piece: OverrideTag) -> Adw.ComboRow:
        paren = _is_paren_form(piece)
        current = piece.args[0] if piece.args else ''
        # Installed fonts plus the tag's own font (kept even when not
        # installed, mirroring the style editors' font dropdown).
        families = merge_font_families(_installed_fonts(), [current])
        row = Adw.ComboRow(title=_('Font'), subtitle='\\fn',
                           model=Gtk.StringList.new(families))
        try:
            row.set_selected(families.index(current))
        except ValueError:  # pragma: no cover - merge always includes it
            row.set_selected(0)

        def on_selected(combo_row, _pspec):
            if self._updating:
                return
            item = combo_row.get_selected_item()
            if item is None:
                return
            self._set_piece_value(piece, item.get_string(), paren)
            self._emit_changed()

        row.connect('notify::selected', on_selected)
        row.add_suffix(self._make_remove_button(piece, row))
        return row

    def _build_pos_row(self, piece: OverrideTag) -> Adw.PreferencesRow:
        args = [a for a in (piece.args or [])]
        if len(args) == 1 and ',' in args[0]:
            args = [p.strip() for p in args[0].split(',', 1)]
        x = _parse_float(args[0] if args else None)
        y = _parse_float(args[1] if len(args) > 1 else None)

        # The spin range caps what can be entered, but the tag's own value
        # may lie outside it (shown clamped) or carry decimals. Only the
        # coordinate whose spin the user touched is rewritten; the other
        # keeps its current argument verbatim.
        current = [
            args[0] if args else '0',
            args[1] if len(args) > 1 else '0',
        ]

        def on_change(index: int, value: float):
            current[index] = _format_number(value)
            piece.args = list(current)
            piece.raw = '\\pos({},{})'.format(*current)
            self._emit_changed()

        return self._build_multi_spin_row(
            piece,
            title=_('Position'),
            subtitle='\\pos(x,y)',
            fields=[
                ('X', x, _POS_RANGE[0], _POS_RANGE[1], 1, 100),
                ('Y', y, _POS_RANGE[0], _POS_RANGE[1], 1, 100),
            ],
            width_chars=4,
            on_change=on_change,
        )

    def _build_alignment_row(self, piece: OverrideTag) -> Adw.ActionRow:
        paren = _is_paren_form(piece)
        val = int(round(_parse_float(piece.args[0] if piece.args else None, 2.0)))
        val = max(1, min(9, val))
        row = Adw.ActionRow(title=_('Alignment'), subtitle='\\an')
        grid = AlignmentGrid()
        grid.set_valign(Gtk.Align.CENTER)
        grid.set_margin_top(6)
        grid.set_margin_bottom(6)
        grid.set_value(val)
        row.add_suffix(grid)

        def on_value_changed(_grid, new_val):
            if self._updating:
                return
            self._set_piece_value(piece, str(int(new_val)), paren)
            self._emit_changed()

        grid.connect('value-changed', on_value_changed)
        row.add_suffix(self._make_remove_button(piece, row))
        return row

    def _build_alpha_row(self, piece: OverrideTag) -> Adw.SpinRow:
        paren = _is_paren_form(piece)
        alpha = _parse_alpha_arg(piece.args[0] if piece.args else '')
        row = Adw.SpinRow(
            title=_(ALPHA_TAG_TITLES[piece.name]),
            subtitle='\\' + piece.name,
            adjustment=Gtk.Adjustment(
                value=alpha, lower=0, upper=255,
                step_increment=1, page_increment=16, page_size=0,
            ),
            digits=0,
        )
        row.set_numeric(True)

        def on_value_changed(spin_row, _pspec):
            if self._updating:
                return
            val = max(0, min(255, int(round(spin_row.get_value()))))
            self._set_piece_value(piece, f'&H{val:02X}&', paren)
            self._emit_changed()

        row.connect('notify::value', on_value_changed)
        row.add_suffix(self._make_remove_button(piece, row))
        return row

    def _build_fad_row(self, piece: OverrideTag) -> Adw.PreferencesRow:
        args = [a for a in (piece.args or [])]
        if len(args) == 1 and ',' in args[0]:
            args = [p.strip() for p in args[0].split(',', 1)]
        t_in = _parse_float(args[0] if args else None)
        t_out = _parse_float(args[1] if len(args) > 1 else None)

        current = [
            args[0] if args else '0',
            args[1] if len(args) > 1 else '0',
        ]

        def on_change(index: int, value: float):
            current[index] = _format_number(value)
            piece.args = list(current)
            piece.raw = '\\fad({},{})'.format(*current)
            self._emit_changed()

        return self._build_multi_spin_row(
            piece,
            title=_('Fade'),
            subtitle='\\fad(in,out)',
            fields=[
                (_('In'), t_in, _FAD_RANGE[0], _FAD_RANGE[1], 50, 200),
                (_('Out'), t_out, _FAD_RANGE[0], _FAD_RANGE[1], 50, 200),
            ],
            width_chars=5,
            on_change=on_change,
        )

    def _build_move_row(self, piece: OverrideTag) -> Adw.PreferencesRow:
        args = [a for a in (piece.args or [])]
        if len(args) == 1 and ',' in args[0]:
            args = [p.strip() for p in args[0].split(',')]
        x1 = _parse_float(args[0] if len(args) > 0 else None)
        y1 = _parse_float(args[1] if len(args) > 1 else None)
        x2 = _parse_float(args[2] if len(args) > 2 else None)
        y2 = _parse_float(args[3] if len(args) > 3 else None)

        current = [
            args[0] if len(args) > 0 else '0',
            args[1] if len(args) > 1 else '0',
            args[2] if len(args) > 2 else '0',
            args[3] if len(args) > 3 else '0',
        ] + list(args[4:])

        def on_change(index: int, value: float):
            current[index] = _format_number(value)
            piece.args = list(current)
            piece.raw = '\\move({})'.format(','.join(current))
            self._emit_changed()

        return self._build_multi_spin_row(
            piece,
            title=_('Move'),
            subtitle='\\move(x1,y1,x2,y2)',
            fields=[
                ('X1', x1, _POS_RANGE[0], _POS_RANGE[1], 1, 100),
                ('Y1', y1, _POS_RANGE[0], _POS_RANGE[1], 1, 100),
                ('X2', x2, _POS_RANGE[0], _POS_RANGE[1], 1, 100),
                ('Y2', y2, _POS_RANGE[0], _POS_RANGE[1], 1, 100),
            ],
            width_chars=4,
            on_change=on_change,
        )

    def _build_raw_row(self, piece: OverrideTag, display_text: str | None = None) -> Adw.EntryRow:
        row = Adw.EntryRow(title=_('Tag'))
        initial_text = piece.raw if display_text is None else display_text
        row.set_text(initial_text)
        invalid_msg = _("Must start with '\\', have balanced (), and no {}")
        if not _valid_raw_tag(initial_text):
            row.add_css_class('error')
            row.set_tooltip_text(invalid_msg)

        def on_text_changed(entry_row, _pspec):
            if self._updating:
                return
            text = entry_row.get_text()
            if not _valid_raw_tag(text):
                entry_row.add_css_class('error')
                entry_row.set_tooltip_text(invalid_msg)
                return  # keep the last good value
            entry_row.remove_css_class('error')
            entry_row.set_tooltip_text('')
            piece.raw = text
            reparsed = parse_tag_segment(text[1:])
            if reparsed is not None:
                piece.name = reparsed.name
                piece.args = reparsed.args
            self._emit_changed()

        row.connect('notify::text', on_text_changed)
        row.add_suffix(self._make_remove_button(piece, row))
        return row
