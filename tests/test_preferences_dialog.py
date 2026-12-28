"""GTK widget tests for the unified PreferencesDialog (P1.1)."""

import pytest

from gsub.preferences import AppPreferences, load_preferences
from gsub.quality import QualitySettings
from gsub.resources import register_resources

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gdk, Gtk

    register_resources()
    Gtk.init()
    Adw.init()
    _HAS_DISPLAY = Gdk.Display.get_default() is not None
except Exception:  # pragma: no cover - environment without GTK
    _HAS_DISPLAY = False

pytestmark = pytest.mark.skipif(
    not _HAS_DISPLAY, reason="no display available for GTK widget tests"
)


def _make_dialog(tmp_path, prefs=None, on_change=None):
    from gsub.widgets.preferences_dialog import PreferencesDialog

    window = Adw.Window()
    dlg = PreferencesDialog(
        window,
        preferences=prefs,
        config_dir=str(tmp_path),
        on_change=on_change,
    )
    return window, dlg


def test_preferences_dialog_loads_initial_values(tmp_path):
    prefs = AppPreferences(
        color_scheme="dark",
        default_new_format="ass",
        default_encoding="cp1256",
        autosave_recovery_enabled=False,
        autosave_interval_seconds=25,
        recent_files_limit=7,
        default_play_res_x=1280,
        default_play_res_y=720,
        default_font="Noto Sans Arabic",
        default_fontsize=48,
        text_undo_coalesce_ms=800,
        highlight_quality_issues_live=False,
        default_waveform_enabled=True,
        timeline_snap_enabled=False,
        timeline_auto_follow=False,
        default_volume=0.75,
        waveform_cache_max_mb=350,
        quality_settings=QualitySettings(max_cps=18.0, max_chars_per_line=38),
    )
    win, dlg = _make_dialog(tmp_path, prefs=prefs)
    try:
        read_back = dlg.get_preferences()
        assert read_back.color_scheme == "dark"
        assert read_back.default_new_format == "ass"
        assert read_back.default_encoding == "cp1256"
        assert read_back.autosave_recovery_enabled is False
        assert dlg.autosave_interval_row.get_sensitive() is False
        assert read_back.autosave_interval_seconds == 25
        assert read_back.recent_files_limit == 7
        assert read_back.default_play_res_x == 1280
        assert read_back.default_play_res_y == 720
        assert read_back.default_font == "Noto Sans Arabic"
        assert read_back.default_fontsize == 48
        assert read_back.text_undo_coalesce_ms == 800
        assert read_back.highlight_quality_issues_live is False
        assert read_back.default_waveform_enabled is True
        assert read_back.timeline_snap_enabled is False
        assert read_back.timeline_auto_follow is False
        assert read_back.default_volume == pytest.approx(0.75)
        assert read_back.waveform_cache_max_mb == 350
        assert read_back.quality_settings.max_cps == 18.0
        assert read_back.quality_settings.max_chars_per_line == 38
    finally:
        win.destroy()


def test_preferences_dialog_persists_changes_and_emits_signal(tmp_path):
    received = []
    signals = []
    win, dlg = _make_dialog(
        tmp_path,
        prefs=AppPreferences(),
        on_change=received.append,
    )
    dlg.connect("preferences-changed", lambda _d, p: signals.append(p))
    try:
        dlg.color_scheme_row.set_selected(1)  # light
        dlg.default_new_format_row.set_selected(3)  # vtt
        dlg.default_fontsize_row.set_value(500)
        dlg.timeline_snap_row.set_active(False)
        dlg.max_chars_row.set_value(36)

        assert len(received) >= 5
        assert len(signals) >= 5
        latest = signals[-1]
        assert latest.color_scheme == "light"
        assert latest.default_new_format == "vtt"
        assert latest.default_fontsize == 500
        assert latest.timeline_snap_enabled is False
        assert latest.quality_settings.max_chars_per_line == 36

        reloaded = load_preferences(config_dir=str(tmp_path))
        assert reloaded.color_scheme == "light"
        assert reloaded.default_new_format == "vtt"
        assert reloaded.default_fontsize == 500
        assert reloaded.timeline_snap_enabled is False
        assert reloaded.quality_settings.max_chars_per_line == 36
    finally:
        win.destroy()


def test_preferences_dialog_rejects_invalid_quality_durations(tmp_path):
    win, dlg = _make_dialog(tmp_path, prefs=AppPreferences())
    try:
        dlg.min_duration_row.set_value(9000)
        assert dlg.quality_error_label.get_visible() is True
        assert dlg.preferences.quality_settings.min_duration_ms == 1000
    finally:
        win.destroy()


def test_preferences_dialog_page_titles_are_concise_and_have_no_raw_amp_entity(tmp_path):
    from pathlib import Path
    import shutil
    import subprocess

    blp_path = Path(__file__).parent.parent / "data" / "blueprints" / "preferences-dialog.blp"
    blp_text = blp_path.read_text(encoding="utf-8")
    assert "content-width: 820;" in blp_text
    assert 'title: _("General");' in blp_text
    assert 'title: _("Editor");' in blp_text
    assert 'title: _("Playback");' in blp_text
    assert 'title: _("Quality");' in blp_text
    assert 'title: _("Translation");' in blp_text
    assert "Editor & ASS" not in blp_text
    assert "Video & Timeline" not in blp_text

    if shutil.which("blueprint-compiler"):
        import xml.etree.ElementTree as ET

        ui_out = tmp_path / "preferences-dialog.ui"
        subprocess.run(
            ["blueprint-compiler", "compile", "--output", str(ui_out), str(blp_path)],
            check=True,
        )
        ui_text = ui_out.read_text(encoding="utf-8")
        root = ET.fromstring(ui_text)
        page_titles = [
            prop.text
            for obj in root.iter("object")
            if obj.attrib.get("class") == "AdwPreferencesPage"
            for prop in obj.findall("property")
            if prop.attrib.get("name") == "title"
        ]
        assert page_titles == ["General", "Editor", "Playback", "Quality", "Translation"]
        assert ">Appearance<" in ui_text
        assert ">Spell Checking<" in ui_text
        assert ">Reset to Defaults<" in ui_text


def test_preferences_dialog_tabs_fit_without_ellipsizing(tmp_path):
    from gi.repository import GLib

    def descendants(widget):
        child = widget.get_first_child()
        while child is not None:
            yield child
            yield from descendants(child)
            child = child.get_next_sibling()

    def pump():
        ctx = GLib.MainContext.default()
        for _ in range(20):
            ctx.iteration(False)

    win, dlg = _make_dialog(tmp_path, prefs=AppPreferences())
    win.set_default_size(1200, 800)
    win.set_content(Gtk.Box())
    try:
        win.present()
        pump()
        dlg.present(win)
        pump()
        assert dlg.get_content_width() == 820

        vs_wide = next(
            w
            for w in descendants(dlg)
            if isinstance(w, Adw.ViewSwitcher)
            and w.get_policy() == Adw.ViewSwitcherPolicy.WIDE
        )
        _min_w, nat_w, _, _ = vs_wide.measure(Gtk.Orientation.HORIZONTAL, -1)
        # Wide switcher natural width must fit cleanly inside 820px header bar
        # with comfortable headroom for translations.
        assert nat_w <= 700

        if vs_wide.get_mapped():
            labels = [
                w
                for w in descendants(vs_wide)
                if isinstance(w, Gtk.Label) and w.get_mapped() and w.get_text()
            ]
            assert [lbl.get_text() for lbl in labels] == [
                "General",
                "Editor",
                "Playback",
                "Quality",
                "Translation",
            ]
            assert all(not lbl.get_layout().is_ellipsized() for lbl in labels)
    finally:
        dlg.force_close()
        win.destroy()
        pump()


def test_preferences_dialog_reset_to_defaults_cancel_and_confirm(tmp_path):
    import json

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps({"window_width": 1234, "recent_files": [{"path": "/tmp/a.srt"}]}),
        encoding="utf-8",
    )

    custom = AppPreferences(
        color_scheme="dark",
        default_new_format="ass",
        default_encoding="cp1256",
        autosave_recovery_enabled=False,
        default_fontsize=48,
        spellcheck_enabled=False,
        spellcheck_language="en_GB",
        timeline_snap_enabled=False,
        default_volume=0.5,
        quality_settings=QualitySettings(max_cps=18.0, max_lines=3),
    )
    received = []
    signals = []
    win, dlg = _make_dialog(tmp_path, prefs=custom, on_change=received.append)
    dlg.connect("preferences-changed", lambda _d, p: signals.append(p))
    try:
        # Cancel leaves all custom settings untouched.
        dlg.reset_defaults_row.emit("activated")
        alert = dlg._reset_dialog
        assert isinstance(alert, Adw.AlertDialog)
        assert alert.get_default_response() == "cancel"
        assert alert.get_close_response() == "cancel"
        alert.emit("response", "cancel")
        alert.force_close()

        assert dlg.get_preferences() == custom
        assert received == []
        assert signals == []

        # Confirm resets all controls, persists defaults, and notifies listeners once.
        dlg.reset_defaults_row.emit("activated")
        alert = dlg._reset_dialog
        assert isinstance(alert, Adw.AlertDialog)
        alert.emit("response", "reset")
        alert.force_close()

        defaults = AppPreferences()
        assert dlg.get_preferences() == defaults
        assert load_preferences(config_dir=str(tmp_path)) == defaults
        assert received == [defaults]
        assert signals == [defaults]

        # Window geometry and recent files stay intact.
        cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert cfg_data["window_width"] == 1234
        assert cfg_data["recent_files"] == [{"path": "/tmp/a.srt"}]
    finally:
        win.destroy()


def test_preferences_dialog_reset_double_activation_does_not_stack_dialogs(
    tmp_path, monkeypatch
):
    from gsub.widgets import preferences_dialog as pref_dlg_mod

    created = []
    real_new = pref_dlg_mod.Adw.AlertDialog.new

    def counting_new(*args, **kwargs):
        dlg_obj = real_new(*args, **kwargs)
        created.append(dlg_obj)
        return dlg_obj

    monkeypatch.setattr(pref_dlg_mod.Adw.AlertDialog, "new", counting_new)

    win, dlg = _make_dialog(tmp_path, prefs=AppPreferences())
    try:
        dlg.reset_defaults_row.emit("activated")
        first = dlg._reset_dialog
        assert first is not None
        assert len(created) == 1

        # Second activation while dialog is still open is ignored.
        dlg.reset_defaults_row.emit("activated")
        assert len(created) == 1
        assert dlg._reset_dialog is first

        # Responding clears the reference so a subsequent activation opens a new dialog.
        first.emit("response", "cancel")
        first.force_close()
        assert dlg._reset_dialog is None

        dlg.reset_defaults_row.emit("activated")
        second = dlg._reset_dialog
        assert second is not None
        assert second is not first
        assert len(created) == 2

        # Force-closing clears the reference cleanly via the closed signal.
        second.force_close()
        assert dlg._reset_dialog is None
    finally:
        win.destroy()


def test_apply_color_scheme_updates_style_manager():
    from gsub.resources import apply_color_scheme

    manager = Adw.StyleManager.get_default()
    try:
        apply_color_scheme("dark")
        assert manager.get_color_scheme() == Adw.ColorScheme.FORCE_DARK

        apply_color_scheme("light")
        assert manager.get_color_scheme() == Adw.ColorScheme.FORCE_LIGHT

        apply_color_scheme("system")
        assert manager.get_color_scheme() == Adw.ColorScheme.DEFAULT

        apply_color_scheme("unknown")
        assert manager.get_color_scheme() == Adw.ColorScheme.DEFAULT
    finally:
        manager.set_color_scheme(Adw.ColorScheme.DEFAULT)


def test_preferences_dialog_normalizes_shift_jis_encoding(tmp_path):
    prefs = AppPreferences(default_encoding="shift-jis")
    win, dlg = _make_dialog(tmp_path, prefs=prefs)
    try:
        assert dlg.get_preferences().default_encoding == "shift_jis"
        selected = dlg.default_encoding_row.get_selected_item().get_string()
        assert selected == "Shift-JIS"
    finally:
        win.destroy()


def test_preferences_dialog_spellcheck_controls_with_languages(tmp_path, monkeypatch):
    from gsub import spellcheck

    monkeypatch.setattr(
        spellcheck, "available_languages", lambda: ["ar", "en_US", "fr_FR"]
    )
    received = []
    win, dlg = _make_dialog(
        tmp_path,
        prefs=AppPreferences(spellcheck_enabled=True, spellcheck_language="en_US"),
        on_change=received.append,
    )
    try:
        model = dlg.spellcheck_language_row.get_model()
        labels = [model.get_string(i) for i in range(model.get_n_items())]
        assert labels == ["Automatic", "ar", "en_US", "fr_FR"]
        assert dlg.spellcheck_enabled_row.get_active() is True
        assert dlg.spellcheck_language_row.get_sensitive() is True
        assert dlg.spellcheck_language_row.get_subtitle() == ""
        assert dlg.get_preferences().spellcheck_language == "en_US"

        # Switching language persists and notifies.
        dlg.spellcheck_language_row.set_selected(3)  # fr_FR
        assert dlg.get_preferences().spellcheck_language == "fr_FR"
        assert load_preferences(config_dir=str(tmp_path)).spellcheck_language == "fr_FR"
        assert received[-1].spellcheck_language == "fr_FR"

        # Disabling inline spell checking makes dictionary language insensitive.
        dlg.spellcheck_enabled_row.set_active(False)
        assert dlg.spellcheck_language_row.get_sensitive() is False
        assert load_preferences(config_dir=str(tmp_path)).spellcheck_enabled is False

        # Re-enabling makes dictionary language sensitive again.
        dlg.spellcheck_enabled_row.set_active(True)
        assert dlg.spellcheck_language_row.get_sensitive() is True

        # Unknown saved language code is preserved without clobbering.
        dlg.set_preferences(
            AppPreferences(spellcheck_enabled=True, spellcheck_language="xx_YY")
        )
        assert dlg.get_preferences().spellcheck_language == "xx_YY"
        model = dlg.spellcheck_language_row.get_model()
        labels = [model.get_string(i) for i in range(model.get_n_items())]
        assert "xx_YY" in labels
    finally:
        win.destroy()


def test_preferences_dialog_spellcheck_empty_dictionaries_fallback(
    tmp_path, monkeypatch
):
    from gsub import spellcheck

    monkeypatch.setattr(spellcheck, "available_languages", lambda: [])
    win, dlg = _make_dialog(
        tmp_path,
        prefs=AppPreferences(spellcheck_enabled=True, spellcheck_language="fr_FR"),
    )
    try:
        assert dlg.spellcheck_language_row.get_sensitive() is False
        assert (
            dlg.spellcheck_language_row.get_subtitle()
            == "No spell-check dictionaries found"
        )
        # Saved language is preserved even when dictionaries are absent.
        assert dlg.get_preferences().spellcheck_language == "fr_FR"

        # Toggling spellcheck off/on keeps language row insensitive.
        dlg.spellcheck_enabled_row.set_active(False)
        assert dlg.spellcheck_language_row.get_sensitive() is False
        dlg.spellcheck_enabled_row.set_active(True)
        assert dlg.spellcheck_language_row.get_sensitive() is False

        # Reset to Defaults restores defaults while keeping fallback insensitive.
        dlg._apply_reset_to_defaults()
        defaults = AppPreferences()
        assert dlg.get_preferences().spellcheck_enabled is defaults.spellcheck_enabled
        assert dlg.get_preferences().spellcheck_language == defaults.spellcheck_language
        assert dlg.spellcheck_language_row.get_sensitive() is False
        assert (
            dlg.spellcheck_language_row.get_subtitle()
            == "No spell-check dictionaries found"
        )
    finally:
        win.destroy()
