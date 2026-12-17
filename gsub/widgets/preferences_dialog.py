"""Unified Application Preferences dialog backed by AppPreferences."""

from __future__ import annotations

from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, GObject, Gtk  # noqa: E402

from gsub.preferences import (  # noqa: E402
    AppPreferences,
    load_preferences,
    save_preferences,
)
from gsub.quality import QualitySettings  # noqa: E402
from gsub.resources import N_, get_translator, template_resource_path  # noqa: E402

_ = get_translator()

FORMAT_CHOICES: tuple[tuple[str, str], ...] = (
    ("srt", N_("SubRip (.srt)")),
    ("ass", N_("Advanced SubStation Alpha (.ass)")),
    ("ssa", N_("SubStation Alpha (.ssa)")),
    ("vtt", N_("WebVTT (.vtt)")),
)

ENCODING_CHOICES: tuple[tuple[str, str], ...] = (
    ("auto", N_("Auto-detect")),
    ("utf-8", N_("UTF-8")),
    ("utf-8-sig", N_("UTF-8 with BOM")),
    ("utf-16-le", N_("UTF-16 LE")),
    ("utf-16-be", N_("UTF-16 BE")),
    ("cp1252", N_("Windows-1252")),
    ("cp1256", N_("Windows-1256 (Arabic)")),
    ("cp1251", N_("Windows-1251 (Cyrillic)")),
    ("iso-8859-1", N_("ISO-8859-1")),
    ("iso-8859-6", N_("ISO-8859-6")),
    ("shift_jis", N_("Shift-JIS")),
    ("gbk", N_("GBK")),
    ("euc-kr", N_("EUC-KR")),
)


@Gtk.Template(resource_path=template_resource_path("preferences-dialog"))
class PreferencesDialog(Adw.PreferencesDialog):
    """Unified Preferences dialog for General, Editor & ASS, Video & Timeline, and Quality."""

    __gtype_name__ = "GsubPreferencesDialog"

    __gsignals__ = {
        "preferences-changed": (GObject.SignalFlags.RUN_FIRST, None, (object,)),
    }

    # General
    default_new_format_row = Gtk.Template.Child()
    default_encoding_row = Gtk.Template.Child()
    recent_files_limit_row = Gtk.Template.Child()
    autosave_enabled_row = Gtk.Template.Child()
    autosave_interval_row = Gtk.Template.Child()

    # Editor & ASS
    undo_coalesce_row = Gtk.Template.Child()
    live_quality_row = Gtk.Template.Child()
    play_res_x_row = Gtk.Template.Child()
    play_res_y_row = Gtk.Template.Child()
    default_font_row = Gtk.Template.Child()
    default_fontsize_row = Gtk.Template.Child()

    # Video & Timeline
    default_waveform_row = Gtk.Template.Child()
    timeline_snap_row = Gtk.Template.Child()
    timeline_auto_follow_row = Gtk.Template.Child()
    waveform_cache_mb_row = Gtk.Template.Child()
    default_volume_row = Gtk.Template.Child()
    playback_speed_row = Gtk.Template.Child()
    subtitle_scale_row = Gtk.Template.Child()
    cue_pre_roll_row = Gtk.Template.Child()
    cue_post_roll_row = Gtk.Template.Child()

    # Quality
    max_cps_row = Gtk.Template.Child()
    max_chars_row = Gtk.Template.Child()
    max_lines_row = Gtk.Template.Child()
    min_duration_row = Gtk.Template.Child()
    max_duration_row = Gtk.Template.Child()
    min_gap_row = Gtk.Template.Child()
    check_overlaps_row = Gtk.Template.Child()
    quality_error_label = Gtk.Template.Child()

    def __init__(
        self,
        parent_window=None,
        preferences: Optional[AppPreferences] = None,
        config_dir: Optional[str] = None,
        on_change: Optional[Callable[[AppPreferences], None]] = None,
    ):
        super().__init__()
        self.parent_window = parent_window
        self._config_dir = config_dir
        self._on_change = on_change
        self._loading = False
        self._encoding_choices: list[tuple[str, str]] = list(ENCODING_CHOICES)

        self.preferences = (
            preferences
            if isinstance(preferences, AppPreferences)
            else load_preferences(config_dir=self._config_dir)
        )

        self.default_new_format_row.set_model(
            Gtk.StringList.new([_(label) for _code, label in FORMAT_CHOICES])
        )
        self._rebuild_encoding_model(self.preferences.default_encoding)

        self.set_preferences(self.preferences)
        self._connect_signals()

    def _rebuild_encoding_model(self, current_encoding: str) -> None:
        choices = list(ENCODING_CHOICES)
        known_codes = {code.lower().replace("_", "-") for code, _label in choices}
        norm = (current_encoding or "").strip().lower().replace("_", "-")
        if norm and norm not in known_codes:
            choices.append((current_encoding.strip(), current_encoding.strip()))
        self._encoding_choices = choices
        self.default_encoding_row.set_model(
            Gtk.StringList.new([_(label) for _code, label in choices])
        )

    def set_preferences(self, prefs: AppPreferences) -> None:
        """Populate every widget from ``prefs`` without firing change callbacks."""
        self._loading = True
        try:
            self.preferences = prefs
            fmt_codes = [code for code, _label in FORMAT_CHOICES]
            fmt_idx = fmt_codes.index(prefs.default_new_format) if prefs.default_new_format in fmt_codes else 0
            self.default_new_format_row.set_selected(fmt_idx)

            self._rebuild_encoding_model(prefs.default_encoding)
            enc_codes = [code.lower().replace("_", "-") for code, _label in self._encoding_choices]
            norm_enc = (prefs.default_encoding or "").strip().lower().replace("_", "-")
            enc_idx = enc_codes.index(norm_enc) if norm_enc in enc_codes else 0
            self.default_encoding_row.set_selected(enc_idx)

            self.recent_files_limit_row.set_value(prefs.recent_files_limit)
            self.autosave_enabled_row.set_active(prefs.autosave_recovery_enabled)
            self.autosave_interval_row.set_value(prefs.autosave_interval_seconds)
            self.autosave_interval_row.set_sensitive(prefs.autosave_recovery_enabled)

            self.undo_coalesce_row.set_value(prefs.text_undo_coalesce_ms)
            self.live_quality_row.set_active(prefs.highlight_quality_issues_live)
            self.play_res_x_row.set_value(prefs.default_play_res_x)
            self.play_res_y_row.set_value(prefs.default_play_res_y)
            self.default_font_row.set_text(prefs.default_font)
            self.default_fontsize_row.set_value(prefs.default_fontsize)

            self.default_waveform_row.set_active(prefs.default_waveform_enabled)
            self.timeline_snap_row.set_active(prefs.timeline_snap_enabled)
            self.timeline_auto_follow_row.set_active(prefs.timeline_auto_follow)
            self.waveform_cache_mb_row.set_value(prefs.waveform_cache_max_mb)
            self.default_volume_row.set_value(round(prefs.default_volume * 100))
            self.playback_speed_row.set_value(prefs.playback_speed)
            self.subtitle_scale_row.set_value(prefs.subtitle_scale)
            self.cue_pre_roll_row.set_value(prefs.cue_pre_roll_ms)
            self.cue_post_roll_row.set_value(prefs.cue_post_roll_ms)

            qs = prefs.quality_settings
            self.max_cps_row.set_value(qs.max_cps)
            self.max_chars_row.set_value(qs.max_chars_per_line)
            self.max_lines_row.set_value(qs.max_lines)
            self.min_duration_row.set_value(qs.min_duration_ms)
            self.max_duration_row.set_value(qs.max_duration_ms)
            self.min_gap_row.set_value(qs.min_gap_ms)
            self.check_overlaps_row.set_active(qs.check_overlaps)
            self.quality_error_label.set_visible(False)
        finally:
            self._loading = False

    def _connect_signals(self) -> None:
        self.default_new_format_row.connect("notify::selected", self._on_changed)
        self.default_encoding_row.connect("notify::selected", self._on_changed)
        self.recent_files_limit_row.connect("notify::value", self._on_changed)
        self.autosave_enabled_row.connect("notify::active", self._on_changed)
        self.autosave_interval_row.connect("notify::value", self._on_changed)

        self.undo_coalesce_row.connect("notify::value", self._on_changed)
        self.live_quality_row.connect("notify::active", self._on_changed)
        self.play_res_x_row.connect("notify::value", self._on_changed)
        self.play_res_y_row.connect("notify::value", self._on_changed)
        self.default_font_row.connect("notify::text", self._on_changed)
        self.default_fontsize_row.connect("notify::value", self._on_changed)

        self.default_waveform_row.connect("notify::active", self._on_changed)
        self.timeline_snap_row.connect("notify::active", self._on_changed)
        self.timeline_auto_follow_row.connect("notify::active", self._on_changed)
        self.waveform_cache_mb_row.connect("notify::value", self._on_changed)
        self.default_volume_row.connect("notify::value", self._on_changed)
        self.playback_speed_row.connect("notify::value", self._on_changed)
        self.subtitle_scale_row.connect("notify::value", self._on_changed)
        self.cue_pre_roll_row.connect("notify::value", self._on_changed)
        self.cue_post_roll_row.connect("notify::value", self._on_changed)

        for spin in (
            self.max_cps_row,
            self.max_chars_row,
            self.max_lines_row,
            self.min_duration_row,
            self.max_duration_row,
            self.min_gap_row,
        ):
            spin.connect("notify::value", self._on_changed)
        self.check_overlaps_row.connect("notify::active", self._on_changed)

    def get_preferences(self) -> AppPreferences:
        """Read current UI control values into a validated :class:`AppPreferences`."""
        fmt_idx = int(self.default_new_format_row.get_selected())
        fmt_code = FORMAT_CHOICES[fmt_idx][0] if 0 <= fmt_idx < len(FORMAT_CHOICES) else "srt"

        enc_idx = int(self.default_encoding_row.get_selected())
        enc_code = (
            self._encoding_choices[enc_idx][0]
            if 0 <= enc_idx < len(self._encoding_choices)
            else "auto"
        )

        quality = QualitySettings(
            max_cps=float(self.max_cps_row.get_value()),
            max_chars_per_line=int(self.max_chars_row.get_value()),
            max_lines=int(self.max_lines_row.get_value()),
            min_duration_ms=int(self.min_duration_row.get_value()),
            max_duration_ms=int(self.max_duration_row.get_value()),
            min_gap_ms=int(self.min_gap_row.get_value()),
            check_overlaps=bool(self.check_overlaps_row.get_active()),
        )

        return AppPreferences(
            default_new_format=fmt_code,
            default_encoding=enc_code,
            autosave_recovery_enabled=bool(self.autosave_enabled_row.get_active()),
            autosave_interval_seconds=int(self.autosave_interval_row.get_value()),
            recent_files_limit=int(self.recent_files_limit_row.get_value()),
            default_play_res_x=int(self.play_res_x_row.get_value()),
            default_play_res_y=int(self.play_res_y_row.get_value()),
            default_font=self.default_font_row.get_text().strip() or "Arial",
            default_fontsize=int(self.default_fontsize_row.get_value()),
            text_undo_coalesce_ms=int(self.undo_coalesce_row.get_value()),
            highlight_quality_issues_live=bool(self.live_quality_row.get_active()),
            default_waveform_enabled=bool(self.default_waveform_row.get_active()),
            timeline_snap_enabled=bool(self.timeline_snap_row.get_active()),
            timeline_auto_follow=bool(self.timeline_auto_follow_row.get_active()),
            default_volume=float(self.default_volume_row.get_value()) / 100.0,
            waveform_cache_max_mb=int(self.waveform_cache_mb_row.get_value()),
            playback_speed=float(self.playback_speed_row.get_value()),
            cue_pre_roll_ms=int(self.cue_pre_roll_row.get_value()),
            cue_post_roll_ms=int(self.cue_post_roll_row.get_value()),
            subtitle_scale=float(self.subtitle_scale_row.get_value()),
            player_muted=self.preferences.player_muted,
            quality_settings=quality,
        )

    def _on_changed(self, *_args) -> None:
        if self._loading:
            return
        self.autosave_interval_row.set_sensitive(self.autosave_enabled_row.get_active())
        try:
            prefs = self.get_preferences()
        except ValueError:
            self.quality_error_label.set_text(
                _("Maximum duration must be at least the minimum duration.")
            )
            self.quality_error_label.set_visible(True)
            return

        self.quality_error_label.set_visible(False)
        self.preferences = prefs
        save_preferences(prefs, config_dir=self._config_dir)
        if callable(self._on_change):
            self._on_change(prefs)
        self.emit("preferences-changed", prefs)

    def present(self, parent=None) -> None:
        super().present(parent or self.parent_window)
