"""
GTK widget test for the ASS Styles dialog font handling.

Verifies the regression where a style whose font is not installed on the
system was silently replaced by the first installed font (and lost on save).
Requires a display; skipped automatically when none is available.
"""

import pytest
from gsub.models import ASSStyle, SubtitleDocument, SubtitleFormat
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


def _make_dialog(fontname):
    return _make_dialog_for_style(ASSStyle(name="Default", fontname=fontname))


def _make_dialog_for_style(style):
    from gsub.widgets.dialogs import ASSStylesDialog

    doc = SubtitleDocument(format=SubtitleFormat.ASS)
    doc.styles = [style]

    class _FakeParent:
        def __init__(self, document):
            self.document = document

    return ASSStylesDialog(_FakeParent(doc))


def test_uninstalled_font_is_preserved_and_warned():
    dlg = _make_dialog("Sansation-Not-Installed-XYZ")
    # The real (uninstalled) font name stays in the dropdown model.
    assert "Sansation-Not-Installed-XYZ" in dlg._font_families
    # The selected entry reflects the real font, not a fallback.
    assert dlg.style_font.get_selected_item().get_string() == "Sansation-Not-Installed-XYZ"
    # The in-memory style is unchanged (no silent overwrite).
    assert dlg._styles[0].fontname == "Sansation-Not-Installed-XYZ"
    # A warning is shown because the font is missing locally.
    assert dlg.font_warning.get_visible() is True
    assert "Sansation-Not-Installed-XYZ" in dlg.font_warning.get_text()


def test_installed_font_has_no_warning():
    dlg = _make_dialog("Temp")
    if not dlg._installed_fonts:
        pytest.skip("no installed fonts to assert against")
    real = dlg._installed_fonts[0]
    dlg2 = _make_dialog(real)
    assert dlg2._styles[0].fontname == real
    assert dlg2.font_warning.get_visible() is False


# --- Semantic inputs: Alignment / BorderStyle / Encoding ---------------------

def test_alignment_grid_reflects_loaded_style():
    dlg = _make_dialog_for_style(ASSStyle(name="Default", alignment=3))
    assert dlg.alignment_grid.get_value() == 3
    assert dlg.alignment_grid._buttons[3].get_active() is True  # bottom right


def test_border_style_combo_reflects_loaded_style():
    dlg = _make_dialog_for_style(ASSStyle(name="Default", border_style=3))
    assert dlg._border_style_choice.get_value() == 3
    assert dlg.style_border_style.get_selected_item().get_string() == "Opaque Box"


def test_encoding_combo_reflects_loaded_style():
    dlg = _make_dialog_for_style(ASSStyle(name="Default", encoding=178))
    assert dlg._encoding_choice.get_value() == 178
    assert dlg.style_encoding.get_selected_item().get_string() == "Arabic (Windows)"


def test_unknown_encoding_displays_as_custom_and_is_kept():
    dlg = _make_dialog_for_style(ASSStyle(name="Default", encoding=74))
    assert dlg.style_encoding.get_selected_item().get_string() == "74 (custom)"
    # The stored value survives loading (no silent overwrite), and reading the
    # widgets back still yields it.
    dlg._on_style_field_changed()
    assert dlg._styles[0].encoding == 74


def test_semantic_widget_changes_update_style_copy():
    dlg = _make_dialog_for_style(ASSStyle(name="Default"))
    dlg.alignment_grid.set_value(9)
    dlg._border_style_choice.set_value(3)
    dlg._encoding_choice.set_value(0)

    style = dlg._styles[0]
    assert style.alignment == 9
    assert style.border_style == 3
    assert style.encoding == 0


def test_encoding_minus_one_loads_and_applies_without_clamping():
    from gsub.commands import CommandManager
    from gsub.widgets.dialogs import ASSStylesDialog

    # 1. Loading a style with encoding=-1 selects the standard RTL label (not custom).
    dlg_loaded = _make_dialog_for_style(ASSStyle(name="Default", encoding=-1))
    assert dlg_loaded._encoding_choice.get_value() == -1
    assert (
        dlg_loaded.style_encoding.get_selected_item().get_string()
        == "Unicode / Auto BiDi (libass RTL)"
    )

    # 2. Selecting -1 and applying persists encoding=-1 onto the document (undoable).
    doc = SubtitleDocument(format=SubtitleFormat.ASS, styles=[ASSStyle(name="Default", encoding=1)])

    class _FakeEditor:
        def set_document_context(self, _fmt, _names):
            pass

    class _FakeList:
        def refresh(self, preserve_selection=False):
            pass

    class _FakeParent:
        def __init__(self, d):
            self.document = d
            self.command_manager = CommandManager()
            self.editor_panel = _FakeEditor()
            self.subtitle_list = _FakeList()
            self.toasts = []

        def _update_editor_after_change(self):
            pass

        def _update_title(self):
            pass

        def _document_mutated(self):
            pass

        def _refresh_video_preview(self):
            pass

        def _show_toast(self, msg):
            self.toasts.append(msg)

    parent = _FakeParent(doc)
    dlg = ASSStylesDialog(parent)
    dlg._encoding_choice.set_value(-1)
    assert dlg._styles[0].encoding == -1
    dlg.on_apply(None)

    assert doc.styles[0].encoding == -1
    parent.command_manager.undo()
    assert doc.styles[0].encoding == 1


def test_add_style_inherits_rtl_encoding_when_document_uses_minus_one():
    dlg_rtl = _make_dialog_for_style(ASSStyle(name="Default", encoding=-1))
    dlg_rtl.on_add_style(None)
    assert len(dlg_rtl._styles) == 2
    assert dlg_rtl._styles[1].encoding == -1

    dlg_ltr = _make_dialog_for_style(ASSStyle(name="Default", encoding=1))
    dlg_ltr.on_add_style(None)
    assert len(dlg_ltr._styles) == 2
    assert dlg_ltr._styles[1].encoding == 1


def test_duplicate_style_inline_errors_and_high_limits():
    dlg = _make_dialog_for_style(ASSStyle(name="Default", fontsize=500, scale_x=1500.0))
    assert int(dlg.style_fontsize.get_value()) == 500
    assert float(dlg.style_scale_x.get_value()) == 1500.0

    # Duplicate style creates a unique copy
    dlg.on_duplicate_style(None)
    assert len(dlg._styles) == 2
    assert dlg._styles[1].name == "Default Copy"
    assert dlg._styles[1].fontsize == 500

    # Inline error banner on validation error (no toast behind modal)
    dlg._styles[1].name = "Default"
    dlg.on_apply(None)
    assert dlg.error_banner.get_revealed() is True
    assert "unique" in dlg.error_banner.get_title().lower()

    # Comma in style name also reveals inline banner
    dlg._styles[1].name = "Bad,Name"
    dlg.on_apply(None)
    assert dlg.error_banner.get_revealed() is True
    assert "comma" in dlg.error_banner.get_title().lower()


def test_ass_info_dialog_includes_play_res_common_keys():
    from gsub.widgets.dialogs import ASSInfoDialog

    keys = [k for k, _label in ASSInfoDialog.COMMON_KEYS]
    assert "PlayResX" in keys
    assert "PlayResY" in keys


def test_time_shift_dialog_target_and_scale_timing_dialog():
    from gsub.commands import CommandManager
    from gsub.models import SubtitleEntry, TimeCode
    from gsub.widgets.dialogs import ScaleTimingDialog, TimeShiftDialog

    doc = SubtitleDocument(
        format=SubtitleFormat.SRT,
        entries=[
            SubtitleEntry(1, TimeCode.from_milliseconds(1000), TimeCode.from_milliseconds(3000), "Hi"),
        ],
    )

    class _FakeList:
        def get_selected_positions(self):
            return [0]

        def refresh(self, preserve_selection=False):
            pass

    class _FakeParent:
        def __init__(self, d):
            self.document = d
            self.subtitle_list = _FakeList()
            self.command_manager = CommandManager()
            self.toasts = []

        def _update_title(self):
            pass

        def _document_mutated(self):
            pass

        def _refresh_video_preview(self):
            pass

        def _show_toast(self, msg):
            self.toasts.append(msg)

    parent = _FakeParent(doc)
    ts_dlg = TimeShiftDialog(parent)
    assert ts_dlg.target == "both"
    ts_dlg.target_row.set_selected(1)  # Start Only
    assert ts_dlg.target == "start"
    ts_dlg.offset_row.set_value(500)
    ts_dlg.on_apply(None)
    assert doc.entries[0].start_time.total_milliseconds == 1500
    assert doc.entries[0].end_time.total_milliseconds == 3000

    scale_dlg = ScaleTimingDialog(parent)
    scale_dlg.mode_row.set_selected(1)  # Direct Multiplier
    scale_dlg.multiplier_spin.set_value(2.0)
    scale_dlg.on_apply(None)
    assert doc.entries[0].start_time.total_milliseconds == 3000
    assert doc.entries[0].end_time.total_milliseconds == 6000


def test_ass_styles_dialog_rename_keystrokes_do_not_corrupt_unrelated_styles():
    from gsub.commands import CommandManager
    from gsub.models import SubtitleEntry, TimeCode
    from gsub.widgets.dialogs import ASSStylesDialog

    doc = SubtitleDocument(
        format=SubtitleFormat.ASS,
        styles=[ASSStyle(name="Default"), ASSStyle(name="Def")],
        entries=[
            SubtitleEntry(1, TimeCode(0, 0, 1, 0), TimeCode(0, 0, 2, 0), "A", style="Default"),
            SubtitleEntry(2, TimeCode(0, 0, 3, 0), TimeCode(0, 0, 4, 0), "B", style="Def"),
        ],
    )

    editor_updates = []
    context_updates = []

    class _FakeEditor:
        def set_document_context(self, fmt, names):
            context_updates.append((fmt, list(names)))

    class _FakeList:
        def refresh(self, preserve_selection=False):
            pass

    class _FakeParent:
        def __init__(self, d):
            self.document = d
            self.command_manager = CommandManager()
            self.editor_panel = _FakeEditor()
            self.subtitle_list = _FakeList()
            self.toasts = []

        def _update_editor_after_change(self):
            editor_updates.append(True)

        def _update_title(self):
            pass

        def _document_mutated(self):
            pass

        def _refresh_video_preview(self):
            pass

        def _show_toast(self, msg):
            self.toasts.append(msg)

    parent = _FakeParent(doc)
    dlg = ASSStylesDialog(parent)
    # Simulate backspacing "Default" -> "Defaul" -> ... -> "Def" -> "De" -> "D" -> "Sub"
    for intermediate in ("Defaul", "Defau", "Defa", "Def", "De", "D", "S", "Su", "Sub"):
        dlg.style_name.set_text(intermediate)

    assert dlg._compute_style_renames() == {"Default": "Sub"}
    dlg.on_apply(None)

    assert doc.entries[0].style == "Sub"
    # Unrelated "Def" style must NOT have been rewritten to "Sub"
    assert doc.entries[1].style == "Def"
    assert editor_updates == [True]
    assert "Sub" in context_updates[-1][1]
    assert "Def" in context_updates[-1][1]


def test_ass_styles_dialog_removes_preview_css_provider_on_close(monkeypatch):
    dlg = _make_dialog("Arial")
    provider = dlg._preview_css_provider
    assert provider is not None

    removed = []
    orig_remove = Gtk.StyleContext.remove_provider_for_display

    def track_remove(display, prov):
        removed.append(prov)
        return orig_remove(display, prov)

    monkeypatch.setattr(Gtk.StyleContext, "remove_provider_for_display", track_remove)
    dlg.emit("closed")
    assert provider in removed
    assert dlg._preview_css_provider is None


def test_scale_timing_dialog_escapes_markup_cleanly():
    from gsub.models import SubtitleEntry, TimeCode
    from gsub.widgets.dialogs import ScaleTimingDialog

    doc = SubtitleDocument(
        format=SubtitleFormat.SRT,
        entries=[
            SubtitleEntry(1, TimeCode(0, 0, 1, 0), TimeCode(0, 0, 2, 0), "Hi"),
        ],
    )

    class _FakeParent:
        def __init__(self, d):
            self.document = d

    dlg = ScaleTimingDialog(_FakeParent(doc))
    # SpinRow subtitle with >1.0 / <1.0 must disable markup so Pango does not fail.
    assert dlg.multiplier_spin.get_use_markup() is False
    assert ">1.0" in dlg.multiplier_spin.get_subtitle()
    assert "<1.0" in dlg.multiplier_spin.get_subtitle()

    # Options PreferencesGroup ("Pivot & Preview") must escape '&' for Pango markup.
    options_group = dlg.pivot_spin.get_ancestor(Adw.PreferencesGroup)
    assert options_group is not None
    assert "&amp;" in options_group.get_title()
