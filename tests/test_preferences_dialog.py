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
        dlg.default_new_format_row.set_selected(3)  # vtt
        dlg.default_fontsize_row.set_value(500)
        dlg.timeline_snap_row.set_active(False)
        dlg.max_chars_row.set_value(36)

        assert len(received) >= 4
        assert len(signals) >= 4
        latest = signals[-1]
        assert latest.default_new_format == "vtt"
        assert latest.default_fontsize == 500
        assert latest.timeline_snap_enabled is False
        assert latest.quality_settings.max_chars_per_line == 36

        reloaded = load_preferences(config_dir=str(tmp_path))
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
