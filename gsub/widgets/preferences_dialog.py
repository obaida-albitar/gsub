"""Unified Application Preferences dialog backed by AppPreferences."""

from __future__ import annotations

import os
import threading
import weakref
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, GLib, GObject, Gtk  # noqa: E402

from gsub import spellcheck  # noqa: E402
from gsub.preferences import (  # noqa: E402
    AppPreferences,
    load_preferences,
    save_preferences,
)
from gsub.quality import QualitySettings  # noqa: E402
from gsub.resources import N_, get_translator, template_resource_path  # noqa: E402
from gsub.translation.models import (  # noqa: E402
    LANGUAGES,
    OPENAI_COMPAT_PRESET_ORDER,
    OPENAI_COMPAT_PRESETS,
    PROVIDER_ORDER,
    SOURCE_LANGUAGES,
    TranslationSettings,
)
from gsub.translation.providers import get_provider  # noqa: E402
from gsub.translation.secrets import SecretStore  # noqa: E402

_ = get_translator()

PREFERENCES_PAGE_NAMES: tuple[str, ...] = (
    "general",
    "editor",
    "playback",
    "quality",
    "translation",
)

DEEPL_FORMALITY_CHOICES: tuple[tuple[str, str], ...] = (
    ("default", N_("Default")),
    ("more", N_("More Formal")),
    ("less", N_("Less Formal")),
    ("prefer_more", N_("Prefer More Formal")),
    ("prefer_less", N_("Prefer Less Formal")),
)

_DEFAULT_TEST_SUBTITLE = N_("Verify provider reachability and credentials")

COLOR_SCHEME_CHOICES: tuple[tuple[str, str], ...] = (
    ("system", N_("Follow System")),
    ("light", N_("Light")),
    ("dark", N_("Dark")),
)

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
    """Unified Preferences dialog for General, Editor, Playback, Quality, and Translation."""

    __gtype_name__ = "GsubPreferencesDialog"

    __gsignals__ = {
        "preferences-changed": (GObject.SignalFlags.RUN_FIRST, None, (object,)),
    }

    API_KEY_DEBOUNCE_MS = 350

    # General
    color_scheme_row = Gtk.Template.Child()
    default_new_format_row = Gtk.Template.Child()
    default_encoding_row = Gtk.Template.Child()
    recent_files_limit_row = Gtk.Template.Child()
    autosave_enabled_row = Gtk.Template.Child()
    autosave_interval_row = Gtk.Template.Child()
    reset_defaults_row = Gtk.Template.Child()

    # Editor
    undo_coalesce_row = Gtk.Template.Child()
    live_quality_row = Gtk.Template.Child()
    spellcheck_enabled_row = Gtk.Template.Child()
    spellcheck_language_row = Gtk.Template.Child()
    play_res_x_row = Gtk.Template.Child()
    play_res_y_row = Gtk.Template.Child()
    default_font_row = Gtk.Template.Child()
    default_fontsize_row = Gtk.Template.Child()

    # Playback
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

    # Translation
    translation_page = Gtk.Template.Child()
    translation_provider_group = Gtk.Template.Child()
    translation_provider_row = Gtk.Template.Child()
    openai_preset_row = Gtk.Template.Child()
    openai_base_url_row = Gtk.Template.Child()
    openai_model_row = Gtk.Template.Child()
    gemini_model_row = Gtk.Template.Child()
    deepl_free_api_row = Gtk.Template.Child()
    deepl_formality_row = Gtk.Template.Child()
    libretranslate_url_row = Gtk.Template.Child()
    translation_credentials_group = Gtk.Template.Child()
    api_key_row = Gtk.Template.Child()
    api_key_clear_button = Gtk.Template.Child()
    test_connection_row = Gtk.Template.Child()
    test_connection_spinner = Gtk.Template.Child()
    test_connection_icon = Gtk.Template.Child()
    test_connection_button = Gtk.Template.Child()
    translation_defaults_group = Gtk.Template.Child()
    default_source_lang_row = Gtk.Template.Child()
    default_target_lang_row = Gtk.Template.Child()
    batch_size_row = Gtk.Template.Child()
    timeout_seconds_row = Gtk.Template.Child()
    skip_comments_row = Gtk.Template.Child()
    rtl_polish_row = Gtk.Template.Child()

    def __init__(
        self,
        parent_window=None,
        preferences: Optional[AppPreferences] = None,
        config_dir: Optional[str] = None,
        on_change: Optional[Callable[[AppPreferences], None]] = None,
        secret_store: Optional[SecretStore] = None,
        initial_page: Optional[str] = None,
        initial_translation_provider: Optional[str] = None,
    ):
        super().__init__()
        self.parent_window = parent_window
        self._config_dir = config_dir
        self._on_change = on_change
        self.secret_store = (
            secret_store
            if secret_store is not None
            else SecretStore(config_dir=self._config_dir)
        )
        self._loading = False
        self._loading_api_key = False
        self._loaded_key_source: str = "none"
        self._loaded_key_text: str = ""
        self._provider_preview_only: bool = False
        self._api_key_debounce_id: int = 0
        self._pending_api_key_provider: Optional[str] = None
        self._pending_api_key_text: Optional[str] = None
        self._closed: bool = False
        self._parent_destroy_handler_id: Optional[int] = None
        self._testing_connection = False
        self._test_request_id = 0
        self._reset_dialog = None
        self._encoding_choices: list[tuple[str, str]] = list(ENCODING_CHOICES)
        self._spellcheck_language_choices: list[tuple[str, str]] = [
            ("auto", N_("Automatic"))
        ]
        self._spellcheck_has_dictionaries: bool = False
        self._source_lang_choices: list[tuple[str, str]] = list(SOURCE_LANGUAGES)
        self._target_lang_choices: list[tuple[str, str]] = list(LANGUAGES)

        self.preferences = (
            preferences
            if isinstance(preferences, AppPreferences)
            else load_preferences(config_dir=self._config_dir)
        )

        self.color_scheme_row.set_model(
            Gtk.StringList.new([_(label) for _code, label in COLOR_SCHEME_CHOICES])
        )
        self.default_new_format_row.set_model(
            Gtk.StringList.new([_(label) for _code, label in FORMAT_CHOICES])
        )
        self._rebuild_encoding_model(self.preferences.default_encoding)

        self.translation_provider_row.set_model(
            Gtk.StringList.new([get_provider(pid).display_name for pid in PROVIDER_ORDER])
        )
        self.openai_preset_row.set_model(
            Gtk.StringList.new(
                [OPENAI_COMPAT_PRESETS[pid].display_name for pid in OPENAI_COMPAT_PRESET_ORDER]
            )
        )
        self.deepl_formality_row.set_model(
            Gtk.StringList.new([_(label) for _code, label in DEEPL_FORMALITY_CHOICES])
        )

        self.set_preferences(self.preferences)
        self._connect_signals()

        if initial_translation_provider:
            self.select_translation_provider(initial_translation_provider, emit=False)

        if initial_page and initial_page in PREFERENCES_PAGE_NAMES:
            self.set_visible_page_name(initial_page)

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

    def _rebuild_spellcheck_language_model(self, current_language: str) -> None:
        langs = list(spellcheck.available_languages())
        self._spellcheck_has_dictionaries = bool(langs)
        choices: list[tuple[str, str]] = [("auto", N_("Automatic"))]
        seen: set[str] = {"auto"}
        for code in langs:
            cleaned = (code or "").strip()
            if not cleaned:
                continue
            key = cleaned.lower().replace("-", "_")
            if key not in seen:
                seen.add(key)
                choices.append((cleaned, cleaned))
        saved = (current_language or "auto").strip() or "auto"
        saved_key = saved.lower().replace("-", "_")
        if saved_key != "auto" and saved_key not in seen:
            choices.append((saved, saved))
        self._spellcheck_language_choices = choices
        self.spellcheck_language_row.set_model(
            Gtk.StringList.new([
                _(label) if code == "auto" else label
                for code, label in choices
            ])
        )
        if self._spellcheck_has_dictionaries:
            self.spellcheck_language_row.set_subtitle("")
        else:
            self.spellcheck_language_row.set_subtitle(
                _("No spell-check dictionaries found")
            )

    def _update_spellcheck_row_sensitivity(self) -> None:
        self.spellcheck_language_row.set_sensitive(
            self._spellcheck_has_dictionaries
            and bool(self.spellcheck_enabled_row.get_active())
        )

    def _rebuild_source_lang_model(self, current_lang: str) -> None:
        choices = list(SOURCE_LANGUAGES)
        known = {code.lower() for code, _label in choices}
        cleaned = (current_lang or "auto").strip() or "auto"
        if cleaned.lower() not in known:
            choices.append((cleaned, cleaned))
        self._source_lang_choices = choices
        self.default_source_lang_row.set_model(
            Gtk.StringList.new([
                _(label) if code == "auto" else label for code, label in choices
            ])
        )

    def _rebuild_target_lang_model(self, current_lang: str) -> None:
        choices = list(LANGUAGES)
        known = {code.lower() for code, _label in choices}
        cleaned = (current_lang or "en").strip() or "en"
        if cleaned.lower() not in known:
            choices.append((cleaned, cleaned))
        self._target_lang_choices = choices
        self.default_target_lang_row.set_model(
            Gtk.StringList.new([label for _code, label in choices])
        )

    def _selected_provider_id(self) -> str:
        idx = int(self.translation_provider_row.get_selected())
        return PROVIDER_ORDER[idx] if 0 <= idx < len(PROVIDER_ORDER) else "google_free"

    def _selected_openai_preset_id(self) -> str:
        idx = int(self.openai_preset_row.get_selected())
        return (
            OPENAI_COMPAT_PRESET_ORDER[idx]
            if 0 <= idx < len(OPENAI_COMPAT_PRESET_ORDER)
            else "openai"
        )

    def _update_translation_provider_ui(self, provider_id: str) -> None:
        provider = get_provider(provider_id)
        self.translation_provider_row.set_subtitle(provider.description)

        is_openai = provider_id == "openai_compat"
        self.openai_preset_row.set_visible(is_openai)
        self.openai_base_url_row.set_visible(is_openai)
        self.openai_model_row.set_visible(is_openai)

        self.gemini_model_row.set_visible(provider_id == "gemini")

        is_deepl = provider_id == "deepl"
        self.deepl_free_api_row.set_visible(is_deepl)
        self.deepl_formality_row.set_visible(is_deepl)

        self.libretranslate_url_row.set_visible(provider_id == "libretranslate")
        self.api_key_row.set_visible(provider_id != "google_free")

    def _compute_api_key_status_text(
        self,
        provider_id: str,
        settings: Optional[TranslationSettings] = None,
    ) -> str:
        if provider_id == "google_free":
            return _("No API key required for Google Translate (Free).")

        env_name = self.secret_store.env_var_name(provider_id)
        if env_name and os.environ.get(env_name, "").strip():
            return _("Overridden by environment variable {var}").format(var=env_name)

        if self._loaded_key_source == "keyring":
            return _("Stored securely in GNOME Keyring")
        if self._loaded_key_source == "file":
            return _("Stored in local config file (0600 permissions)")

        active_settings = (
            settings
            if settings is not None
            else self._build_translation_settings(use_visible_provider=True)
        )
        provider = get_provider(provider_id)
        if not provider.requires_api_key(active_settings):
            return _("Optional for local servers")
        return _("No API key saved")

    def _update_api_key_status(
        self,
        provider_id: str,
        settings: Optional[TranslationSettings] = None,
    ) -> None:
        status_text = self._compute_api_key_status_text(provider_id, settings=settings)
        self.translation_credentials_group.set_description(
            GLib.markup_escape_text(status_text)
        )

    def _load_api_key_for_provider(
        self,
        provider_id: str,
        settings: Optional[TranslationSettings] = None,
    ) -> None:
        self._loading_api_key = True
        try:
            if provider_id == "google_free":
                self._loaded_key_source = "none"
                self._loaded_key_text = ""
                self.api_key_row.set_text("")
                self.api_key_clear_button.set_sensitive(False)
            else:
                stored_key, stored_source = self.secret_store.get_stored_key(provider_id)
                self._loaded_key_source = stored_source
                self._loaded_key_text = stored_key
                self.api_key_row.set_text(stored_key)
                self.api_key_clear_button.set_sensitive(bool(stored_key))
        finally:
            self._loading_api_key = False
        self._update_api_key_status(provider_id, settings=settings)

    def _reset_test_connection_ui(self) -> None:
        self._test_request_id += 1
        self._testing_connection = False
        self.test_connection_spinner.set_visible(False)
        self.test_connection_icon.set_visible(False)
        self.test_connection_icon.remove_css_class("success")
        self.test_connection_icon.remove_css_class("error")
        self.test_connection_button.set_sensitive(True)
        self.test_connection_row.set_subtitle(_(_DEFAULT_TEST_SUBTITLE))

    def select_translation_provider(
        self,
        provider_id: str,
        *,
        emit: bool = False,
    ) -> bool:
        """Select a translation provider in the UI.

        When ``emit`` is ``False``, the dialog displays ``provider_id``'s
        configuration rows and API key without firing ``_on_changed()`` or
        overwriting the saved default provider in ``config.json``. Editing the
        API key while previewing still saves that key for the visible provider
        and notifies listeners without changing ``preferences.translation_settings.provider``.
        """
        if provider_id not in PROVIDER_ORDER:
            return False

        self.flush_pending_api_key()
        idx = PROVIDER_ORDER.index(provider_id)
        prev_loading = self._loading
        self._loading = True
        try:
            if emit:
                self._provider_preview_only = False
            else:
                self._provider_preview_only = (
                    provider_id != self.preferences.translation_settings.provider
                )
            if int(self.translation_provider_row.get_selected()) != idx:
                self.translation_provider_row.set_selected(idx)
            self._update_translation_provider_ui(provider_id)
            self._load_api_key_for_provider(
                provider_id,
                settings=self._build_translation_settings(use_visible_provider=True),
            )
            self._reset_test_connection_ui()
        finally:
            self._loading = prev_loading

        if emit:
            self._on_changed()
        return True

    def _cancel_pending_api_key(self) -> None:
        if self._api_key_debounce_id:
            GLib.source_remove(self._api_key_debounce_id)
            self._api_key_debounce_id = 0
        self._pending_api_key_provider = None
        self._pending_api_key_text = None

    def flush_pending_api_key(self, *, notify: bool = True) -> bool:
        """Persist any debounced API key edit immediately.

        Returns ``True`` if a pending edit was written to ``SecretStore``,
        or ``False`` if no debounced edit was pending.
        """
        if self._api_key_debounce_id:
            GLib.source_remove(self._api_key_debounce_id)
            self._api_key_debounce_id = 0
        provider_id = self._pending_api_key_provider
        pending_text = self._pending_api_key_text
        self._pending_api_key_provider = None
        self._pending_api_key_text = None
        if not provider_id or provider_id == "google_free" or pending_text is None:
            return False

        result = self.secret_store.set_api_key(provider_id, pending_text)
        if provider_id == self._selected_provider_id():
            self._loaded_key_text = pending_text
            self._loaded_key_source = "none" if result == "cleared" else result
            self.api_key_clear_button.set_sensitive(bool(pending_text))
            self._update_api_key_status(
                provider_id,
                settings=self._build_translation_settings(use_visible_provider=True),
            )
        if notify:
            if callable(self._on_change):
                self._on_change(self.preferences)
            self.emit("preferences-changed", self.preferences)
        return True

    def _on_api_key_debounce_timeout(self) -> bool:
        self._api_key_debounce_id = 0
        if self._closed:
            self._pending_api_key_provider = None
            self._pending_api_key_text = None
            return GLib.SOURCE_REMOVE
        self.flush_pending_api_key()
        return GLib.SOURCE_REMOVE

    def set_preferences(self, prefs: AppPreferences) -> None:
        """Populate every widget from ``prefs`` without firing change callbacks."""
        self._cancel_pending_api_key()
        self._provider_preview_only = False
        self._loading = True
        try:
            self.preferences = prefs
            scheme_codes = [code for code, _label in COLOR_SCHEME_CHOICES]
            scheme_idx = (
                scheme_codes.index(prefs.color_scheme)
                if prefs.color_scheme in scheme_codes
                else 0
            )
            self.color_scheme_row.set_selected(scheme_idx)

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
            self.spellcheck_enabled_row.set_active(prefs.spellcheck_enabled)
            self._rebuild_spellcheck_language_model(prefs.spellcheck_language)
            spell_keys = [
                code.lower().replace("-", "_")
                for code, _label in self._spellcheck_language_choices
            ]
            norm_lang = (
                (prefs.spellcheck_language or "auto")
                .strip()
                .lower()
                .replace("-", "_")
            )
            spell_idx = spell_keys.index(norm_lang) if norm_lang in spell_keys else 0
            self.spellcheck_language_row.set_selected(spell_idx)
            self._update_spellcheck_row_sensitivity()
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

            ts = prefs.translation_settings
            prov_idx = (
                PROVIDER_ORDER.index(ts.provider) if ts.provider in PROVIDER_ORDER else 0
            )
            self.translation_provider_row.set_selected(prov_idx)

            preset_idx = (
                OPENAI_COMPAT_PRESET_ORDER.index(ts.openai_preset)
                if ts.openai_preset in OPENAI_COMPAT_PRESET_ORDER
                else 0
            )
            self.openai_preset_row.set_selected(preset_idx)
            self.openai_base_url_row.set_text(ts.openai_base_url)
            self.openai_model_row.set_text(ts.openai_model)
            self.gemini_model_row.set_text(ts.gemini_model)
            self.deepl_free_api_row.set_active(ts.deepl_use_free_api)

            formality_codes = [code for code, _label in DEEPL_FORMALITY_CHOICES]
            formality_idx = (
                formality_codes.index(ts.deepl_formality)
                if ts.deepl_formality in formality_codes
                else 0
            )
            self.deepl_formality_row.set_selected(formality_idx)
            self.libretranslate_url_row.set_text(ts.libretranslate_url)

            self._rebuild_source_lang_model(ts.source_language)
            src_codes = [code.lower() for code, _label in self._source_lang_choices]
            src_norm = (ts.source_language or "auto").strip().lower()
            src_idx = src_codes.index(src_norm) if src_norm in src_codes else 0
            self.default_source_lang_row.set_selected(src_idx)

            self._rebuild_target_lang_model(ts.target_language)
            tgt_codes = [code.lower() for code, _label in self._target_lang_choices]
            tgt_norm = (ts.target_language or "en").strip().lower()
            tgt_idx = tgt_codes.index(tgt_norm) if tgt_norm in tgt_codes else 0
            self.default_target_lang_row.set_selected(tgt_idx)

            self.batch_size_row.set_value(ts.batch_size)
            self.timeout_seconds_row.set_value(ts.timeout_seconds)
            self.skip_comments_row.set_active(ts.skip_comments)
            self.rtl_polish_row.set_active(ts.apply_rtl_polish)

            self._update_translation_provider_ui(ts.provider)
            self._load_api_key_for_provider(ts.provider, settings=ts)
            self._reset_test_connection_ui()
        finally:
            self._loading = False

    def _connect_signals(self) -> None:
        self.color_scheme_row.connect("notify::selected", self._on_changed)
        self.default_new_format_row.connect("notify::selected", self._on_changed)
        self.default_encoding_row.connect("notify::selected", self._on_changed)
        self.recent_files_limit_row.connect("notify::value", self._on_changed)
        self.autosave_enabled_row.connect("notify::active", self._on_changed)
        self.autosave_interval_row.connect("notify::value", self._on_changed)
        self.reset_defaults_row.connect("activated", self._on_reset_requested)

        self.undo_coalesce_row.connect("notify::value", self._on_changed)
        self.live_quality_row.connect("notify::active", self._on_changed)
        self.spellcheck_enabled_row.connect("notify::active", self._on_changed)
        self.spellcheck_language_row.connect("notify::selected", self._on_changed)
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

        self.connect("closed", self._on_dialog_closed)
        self.connect("unrealize", self._on_dialog_unrealize)
        self.connect("destroy", self._on_dialog_destroy)
        if self.parent_window is not None and hasattr(self.parent_window, "connect"):
            self_ref = weakref.ref(self)

            def _on_parent_destroy(*_args) -> None:
                dlg = self_ref()
                if dlg is not None:
                    dlg._parent_destroy_handler_id = None
                    dlg._closed = True
                    dlg._cancel_pending_api_key()
                    dlg._test_request_id += 1
                    dlg._testing_connection = False

            self._parent_destroy_handler_id = self.parent_window.connect(
                "destroy", _on_parent_destroy
            )

        self.translation_provider_row.connect(
            "notify::selected", self._on_translation_provider_changed
        )
        self.openai_preset_row.connect(
            "notify::selected", self._on_openai_preset_changed
        )
        self.openai_base_url_row.connect(
            "notify::text", self._on_connection_setting_changed
        )
        self.openai_model_row.connect(
            "notify::text", self._on_connection_setting_changed
        )
        self.gemini_model_row.connect(
            "notify::text", self._on_connection_setting_changed
        )
        self.deepl_free_api_row.connect(
            "notify::active", self._on_connection_setting_changed
        )
        self.deepl_formality_row.connect("notify::selected", self._on_changed)
        self.libretranslate_url_row.connect(
            "notify::text", self._on_connection_setting_changed
        )
        self.api_key_row.connect("notify::text", self._on_api_key_changed)
        self.api_key_clear_button.connect("clicked", self._on_clear_api_key_clicked)
        self.test_connection_button.connect("clicked", self._on_test_connection_clicked)
        self.default_source_lang_row.connect("notify::selected", self._on_changed)
        self.default_target_lang_row.connect("notify::selected", self._on_changed)
        self.batch_size_row.connect("notify::value", self._on_changed)
        self.timeout_seconds_row.connect(
            "notify::value", self._on_connection_setting_changed
        )
        self.skip_comments_row.connect("notify::active", self._on_changed)
        self.rtl_polish_row.connect("notify::active", self._on_changed)

    def _build_translation_settings(
        self, *, use_visible_provider: bool = False
    ) -> TranslationSettings:
        if use_visible_provider or not self._provider_preview_only:
            provider_id = self._selected_provider_id()
        else:
            provider_id = self.preferences.translation_settings.provider
        preset_id = self._selected_openai_preset_id()

        formality_idx = int(self.deepl_formality_row.get_selected())
        formality = (
            DEEPL_FORMALITY_CHOICES[formality_idx][0]
            if 0 <= formality_idx < len(DEEPL_FORMALITY_CHOICES)
            else "default"
        )

        src_idx = int(self.default_source_lang_row.get_selected())
        src_lang = (
            self._source_lang_choices[src_idx][0]
            if 0 <= src_idx < len(self._source_lang_choices)
            else "auto"
        )

        tgt_idx = int(self.default_target_lang_row.get_selected())
        tgt_lang = (
            self._target_lang_choices[tgt_idx][0]
            if 0 <= tgt_idx < len(self._target_lang_choices)
            else "en"
        )

        existing = self.preferences.translation_settings
        return TranslationSettings(
            provider=provider_id,
            source_language=src_lang,
            target_language=tgt_lang,
            openai_preset=preset_id,
            openai_base_url=self.openai_base_url_row.get_text(),
            openai_model=self.openai_model_row.get_text(),
            gemini_model=self.gemini_model_row.get_text(),
            deepl_use_free_api=bool(self.deepl_free_api_row.get_active()),
            deepl_formality=formality,
            libretranslate_url=self.libretranslate_url_row.get_text(),
            batch_size=int(self.batch_size_row.get_value()),
            timeout_seconds=int(self.timeout_seconds_row.get_value()),
            skip_comments=bool(self.skip_comments_row.get_active()),
            apply_rtl_polish=bool(self.rtl_polish_row.get_active()),
            custom_instructions=existing.custom_instructions,
            glossary=existing.glossary,
        )

    def get_preferences(self) -> AppPreferences:
        """Read current UI control values into a validated :class:`AppPreferences`."""
        scheme_idx = int(self.color_scheme_row.get_selected())
        scheme_code = (
            COLOR_SCHEME_CHOICES[scheme_idx][0]
            if 0 <= scheme_idx < len(COLOR_SCHEME_CHOICES)
            else "system"
        )

        fmt_idx = int(self.default_new_format_row.get_selected())
        fmt_code = FORMAT_CHOICES[fmt_idx][0] if 0 <= fmt_idx < len(FORMAT_CHOICES) else "srt"

        enc_idx = int(self.default_encoding_row.get_selected())
        enc_code = (
            self._encoding_choices[enc_idx][0]
            if 0 <= enc_idx < len(self._encoding_choices)
            else "auto"
        )

        spell_idx = int(self.spellcheck_language_row.get_selected())
        spell_lang = (
            self._spellcheck_language_choices[spell_idx][0]
            if 0 <= spell_idx < len(self._spellcheck_language_choices)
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
            color_scheme=scheme_code,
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
            spellcheck_enabled=bool(self.spellcheck_enabled_row.get_active()),
            spellcheck_language=spell_lang,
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
            translation_settings=self._build_translation_settings(),
        )

    def _on_translation_provider_changed(self, *_args) -> None:
        if self._loading:
            return
        self.flush_pending_api_key(notify=False)
        self._provider_preview_only = False
        provider_id = self._selected_provider_id()
        self._update_translation_provider_ui(provider_id)
        self._load_api_key_for_provider(
            provider_id,
            settings=self._build_translation_settings(use_visible_provider=True),
        )
        self._reset_test_connection_ui()
        self._on_changed()

    def _on_connection_setting_changed(self, *_args) -> None:
        if self._loading:
            return
        self._reset_test_connection_ui()
        self._on_changed()

    def _on_openai_preset_changed(self, *_args) -> None:
        if self._loading:
            return
        preset_id = self._selected_openai_preset_id()
        preset = OPENAI_COMPAT_PRESETS.get(preset_id)
        if preset is not None and preset_id != "custom":
            self._loading = True
            try:
                self.openai_base_url_row.set_text(preset.base_url)
                self.openai_model_row.set_text(preset.default_model)
            finally:
                self._loading = False
        self._reset_test_connection_ui()
        self._on_changed()

    def _on_api_key_changed(self, *_args) -> None:
        if self._loading or self._loading_api_key:
            return
        provider_id = self._selected_provider_id()
        if provider_id == "google_free":
            return
        text = self.api_key_row.get_text()
        cleaned = text.strip()
        self.api_key_clear_button.set_sensitive(bool(cleaned))
        if cleaned == self._loaded_key_text:
            self._cancel_pending_api_key()
            return
        self._reset_test_connection_ui()
        self._pending_api_key_provider = provider_id
        self._pending_api_key_text = cleaned
        if self._api_key_debounce_id:
            GLib.source_remove(self._api_key_debounce_id)
        self._api_key_debounce_id = GLib.timeout_add(
            self.API_KEY_DEBOUNCE_MS,
            self._on_api_key_debounce_timeout,
        )

    def _on_clear_api_key_clicked(self, *_args) -> None:
        provider_id = self._selected_provider_id()
        if provider_id == "google_free":
            return
        self._cancel_pending_api_key()
        self.secret_store.delete_api_key(provider_id)
        self._loading_api_key = True
        try:
            self.api_key_row.set_text("")
        finally:
            self._loading_api_key = False
        self._loaded_key_text = ""
        self._loaded_key_source = "none"
        self.api_key_clear_button.set_sensitive(False)
        self._update_api_key_status(
            provider_id,
            settings=self._build_translation_settings(use_visible_provider=True),
        )
        self._reset_test_connection_ui()
        if callable(self._on_change):
            self._on_change(self.preferences)
        self.emit("preferences-changed", self.preferences)

    def _disconnect_parent_destroy_guard(self) -> None:
        handler_id = self._parent_destroy_handler_id
        self._parent_destroy_handler_id = None
        if (
            handler_id is not None
            and self.parent_window is not None
            and hasattr(self.parent_window, "disconnect")
        ):
            try:
                self.parent_window.disconnect(handler_id)
            except Exception:
                pass

    def _on_dialog_closed(self, *_args) -> None:
        self._closed = True
        self.flush_pending_api_key()
        self._test_request_id += 1
        self._testing_connection = False
        self._disconnect_parent_destroy_guard()

    def _on_dialog_unrealize(self, *_args) -> None:
        self._closed = True
        self.flush_pending_api_key(notify=False)
        self._test_request_id += 1
        self._testing_connection = False

    def _on_dialog_destroy(self, *_args) -> None:
        self._closed = True
        self._cancel_pending_api_key()
        self._test_request_id += 1
        self._testing_connection = False
        self._disconnect_parent_destroy_guard()

    def _on_test_connection_clicked(self, *_args) -> None:
        if self._testing_connection:
            return
        self.flush_pending_api_key()
        self._test_request_id += 1
        request_id = self._test_request_id
        self._testing_connection = True
        self.test_connection_button.set_sensitive(False)
        self.test_connection_icon.set_visible(False)
        self.test_connection_icon.remove_css_class("success")
        self.test_connection_icon.remove_css_class("error")
        self.test_connection_spinner.set_visible(True)
        self.test_connection_row.set_subtitle(_("Testing connection…"))

        settings = self._build_translation_settings(use_visible_provider=True)
        provider = get_provider(settings.provider)
        resolved_key = ""
        if settings.provider != "google_free":
            resolved_key, _source = self.secret_store.get_api_key(settings.provider)

        def _worker() -> None:
            try:
                ok, message = provider.test_connection(settings, resolved_key)
            except Exception as exc:
                ok = False
                message = str(exc) or _("Connection test failed.")
            GLib.idle_add(self._finish_connection_test, request_id, ok, message)

        thread = threading.Thread(
            target=_worker,
            name="gsub-translation-test-connection",
            daemon=True,
        )
        thread.start()

    def _finish_connection_test(self, request_id: int, ok: bool, message: str) -> bool:
        if request_id != self._test_request_id:
            return GLib.SOURCE_REMOVE
        self._testing_connection = False
        self.test_connection_spinner.set_visible(False)
        self.test_connection_button.set_sensitive(True)
        clean_msg = (message or "").strip() or (
            _("Connection succeeded.") if ok else _("Connection failed.")
        )
        self.test_connection_row.set_subtitle(clean_msg)
        if ok:
            self.test_connection_icon.set_from_icon_name("emblem-ok-symbolic")
            self.test_connection_icon.remove_css_class("error")
            self.test_connection_icon.add_css_class("success")
        else:
            self.test_connection_icon.set_from_icon_name("dialog-error-symbolic")
            self.test_connection_icon.remove_css_class("success")
            self.test_connection_icon.add_css_class("error")
        self.test_connection_icon.set_visible(True)
        return GLib.SOURCE_REMOVE

    def _on_changed(self, *_args) -> None:
        if self._loading:
            return
        self.autosave_interval_row.set_sensitive(self.autosave_enabled_row.get_active())
        self._update_spellcheck_row_sensitivity()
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
        visible_provider = self._selected_provider_id()
        self._update_api_key_status(
            visible_provider,
            settings=self._build_translation_settings(use_visible_provider=True),
        )
        save_preferences(prefs, config_dir=self._config_dir)
        if callable(self._on_change):
            self._on_change(prefs)
        self.emit("preferences-changed", prefs)

    def _on_reset_requested(self, *_args) -> None:
        if self._reset_dialog is not None:
            return
        dialog = Adw.AlertDialog.new(
            _("Reset All Preferences?"),
            _(
                "All preferences across every tab will be restored to their "
                "default values. Recent files and window size will not be affected."
            ),
        )
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("reset", _("Reset"))
        dialog.set_response_appearance("reset", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        handled = False
        handler_id = None

        def on_response(dlg, response: str) -> None:
            nonlocal handled, handler_id
            if handled:
                return
            handled = True
            if handler_id is not None and hasattr(dlg, "disconnect"):
                dlg.disconnect(handler_id)
                handler_id = None
            if self._reset_dialog is dlg:
                self._reset_dialog = None
            if response == "reset":
                self._apply_reset_to_defaults()

        def on_closed(dlg, *_closed_args) -> None:
            if self._reset_dialog is dlg:
                self._reset_dialog = None

        handler_id = dialog.connect("response", on_response)
        if isinstance(dialog, Adw.Dialog):
            dialog.connect("closed", on_closed)
        self._reset_dialog = dialog
        parent = self if self.get_root() is not None else self.parent_window
        dialog.present(parent)

    def _apply_reset_to_defaults(self) -> None:
        self.flush_pending_api_key(notify=False)
        defaults = AppPreferences()
        self.set_preferences(defaults)
        save_preferences(defaults, config_dir=self._config_dir)
        if callable(self._on_change):
            self._on_change(defaults)
        self.emit("preferences-changed", defaults)
        self.add_toast(Adw.Toast.new(_("Preferences reset to defaults")))

    def present(self, parent=None) -> None:
        self._closed = False
        super().present(parent or self.parent_window)
