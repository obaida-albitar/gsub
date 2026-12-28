"""Unit and GTK widget tests for the Translation preferences tab, Flatpak manifest, and shortcut."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import threading
import time

import pytest

from gsub.preferences import AppPreferences, load_preferences
from gsub.resources import register_resources
from gsub.shortcuts import (
    SECTION_EDITING,
    SHORTCUTS,
    accels_for_action,
)
from gsub.translation.models import (
    OPENAI_COMPAT_PRESET_ORDER,
    OPENAI_COMPAT_PRESETS,
    PROVIDER_ORDER,
    TranslationSettings,
)
from gsub.translation.providers import PROVIDERS
from gsub.translation.secrets import SecretStore

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gdk, GLib, Gtk

    register_resources()
    Gtk.init()
    Adw.init()
    _HAS_DISPLAY = Gdk.Display.get_default() is not None
except Exception:  # pragma: no cover - environment without GTK
    _HAS_DISPLAY = False

pytestmark_gtk = pytest.mark.skipif(
    not _HAS_DISPLAY, reason="no display available for GTK widget tests"
)

_REPO_ROOT = Path(__file__).parent.parent


def _pump(iterations: int = 25) -> None:
    ctx = GLib.MainContext.default()
    for _ in range(iterations):
        ctx.iteration(False)


def _wait_until(predicate, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    ctx = GLib.MainContext.default()
    while time.monotonic() < deadline:
        while ctx.pending():
            ctx.iteration(False)
        if predicate():
            return
        time.sleep(0.01)
    while ctx.pending():
        ctx.iteration(False)
    assert predicate(), "Timed out waiting for GTK async condition"


def _make_dialog(
    tmp_path,
    *,
    prefs=None,
    on_change=None,
    secret_store=None,
    initial_page=None,
    initial_translation_provider=None,
):
    from gsub.widgets.preferences_dialog import PreferencesDialog

    store = (
        secret_store
        if secret_store is not None
        else SecretStore(config_dir=str(tmp_path), enable_keyring=False)
    )
    window = Adw.Window()
    dlg = PreferencesDialog(
        window,
        preferences=prefs,
        config_dir=str(tmp_path),
        on_change=on_change,
        secret_store=store,
        initial_page=initial_page,
        initial_translation_provider=initial_translation_provider,
    )
    return window, dlg, store


# --- Pure-Python / headless checks -------------------------------------- #


@pytest.mark.unit
def test_flatpak_manifest_includes_network_permission():
    manifest = (_REPO_ROOT / "io.github.obaidaalbitar.gsub.yml").read_text(
        encoding="utf-8"
    )
    lines = manifest.splitlines()
    in_finish_args = False
    finish_args: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped == "finish-args:":
            in_finish_args = True
            continue
        if in_finish_args:
            if line and not line[0].isspace():
                break
            if stripped.startswith("- "):
                finish_args.append(stripped[2:].strip())
    assert "--share=network" in finish_args


@pytest.mark.unit
def test_translate_shortcut_registered_and_unique():
    translate_entries = [s for s in SHORTCUTS if s.action == "win.translate"]
    assert len(translate_entries) == 1
    entry = translate_entries[0]
    assert entry.accels == ("<Primary><Alt>t",)
    assert entry.title == "Translate Subtitles"
    assert entry.section == SECTION_EDITING
    assert entry.window_key is False
    assert accels_for_action("win.translate") == ["<Primary><Alt>t"]

    # Positioned right after win.quality-check in SHORTCUTS.
    actions = [s.action for s in SHORTCUTS]
    assert actions.index("win.translate") == actions.index("win.quality-check") + 1

    # No accelerator conflicts with any other action shortcut.
    owners: dict[str, str] = {}
    for shortcut in SHORTCUTS:
        if shortcut.action is None:
            continue
        for accel in shortcut.accels:
            previous = owners.setdefault(accel, shortcut.action)
            assert previous == shortcut.action, (
                f"accel {accel} claimed by both {previous} and {shortcut.action}"
            )


@pytest.mark.unit
def test_preferences_dialog_blueprint_defines_named_pages(tmp_path):
    blp_path = _REPO_ROOT / "data" / "blueprints" / "preferences-dialog.blp"
    blp_text = blp_path.read_text(encoding="utf-8")
    for name in ("general", "editor", "playback", "quality", "translation"):
        assert f'name: "{name}";' in blp_text
    assert 'icon-name: "gsub-translate-symbolic";' in blp_text
    assert "preferences-desktop-locale-symbolic" not in blp_text

    if shutil.which("blueprint-compiler"):
        import xml.etree.ElementTree as ET

        ui_out = tmp_path / "preferences-dialog.ui"
        subprocess.run(
            ["blueprint-compiler", "compile", "--output", str(ui_out), str(blp_path)],
            check=True,
        )
        root = ET.fromstring(ui_out.read_text(encoding="utf-8"))
        page_names = [
            prop.text
            for obj in root.iter("object")
            if obj.attrib.get("class") == "AdwPreferencesPage"
            for prop in obj.findall("property")
            if prop.attrib.get("name") == "name"
        ]
        assert page_names == ["general", "editor", "playback", "quality", "translation"]
        translation_page = next(
            obj
            for obj in root.iter("object")
            if obj.attrib.get("id") == "translation_page"
        )
        icon_props = [
            prop.text
            for prop in translation_page.findall("property")
            if prop.attrib.get("name") == "icon-name"
        ]
        assert icon_props == ["gsub-translate-symbolic"]


# --- GTK widget tests --------------------------------------------------- #


@pytestmark_gtk
def test_open_preferences_dialog_on_translation_page(tmp_path):
    win, dlg, _store = _make_dialog(
        tmp_path,
        prefs=AppPreferences(),
        initial_page="translation",
    )
    try:
        assert dlg.get_visible_page_name() == "translation"
    finally:
        win.destroy()

    # Backwards compatibility: omitting initial_page opens General.
    win2, dlg2, _store2 = _make_dialog(tmp_path, prefs=AppPreferences())
    try:
        assert dlg2.get_visible_page_name() == "general"
    finally:
        win2.destroy()

    # Unknown initial_page falls back cleanly without raising.
    win3, dlg3, _store3 = _make_dialog(
        tmp_path,
        prefs=AppPreferences(),
        initial_page="does-not-exist",
    )
    try:
        assert dlg3.get_visible_page_name() == "general"
    finally:
        win3.destroy()


@pytestmark_gtk
def test_provider_switching_controls_conditional_visibility(tmp_path, monkeypatch):
    for var in (
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "DEEPL_API_KEY",
        "LIBRETRANSLATE_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)

    win, dlg, _store = _make_dialog(
        tmp_path,
        prefs=AppPreferences(),
        initial_page="translation",
    )
    try:
        for idx, pid in enumerate(PROVIDER_ORDER):
            dlg.translation_provider_row.set_selected(idx)
            assert dlg.get_preferences().translation_settings.provider == pid

            assert dlg.openai_preset_row.get_visible() is (pid == "openai_compat")
            assert dlg.openai_base_url_row.get_visible() is (pid == "openai_compat")
            assert dlg.openai_model_row.get_visible() is (pid == "openai_compat")
            assert dlg.gemini_model_row.get_visible() is (pid == "gemini")
            assert dlg.deepl_free_api_row.get_visible() is (pid == "deepl")
            assert dlg.deepl_formality_row.get_visible() is (pid == "deepl")
            assert dlg.libretranslate_url_row.get_visible() is (pid == "libretranslate")
            assert dlg.api_key_row.get_visible() is (pid != "google_free")
            assert dlg.test_connection_row.get_visible() is True

            if pid == "google_free":
                desc = dlg.translation_credentials_group.get_description()
                assert "No API key required" in desc
    finally:
        win.destroy()


@pytestmark_gtk
def test_openai_preset_autofill_and_custom_preservation(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    win, dlg, _store = _make_dialog(
        tmp_path,
        prefs=AppPreferences(
            translation_settings=TranslationSettings(provider="openai_compat")
        ),
        initial_page="translation",
    )
    try:
        # Select Ollama preset -> auto-fills localhost URL & default model.
        ollama_idx = OPENAI_COMPAT_PRESET_ORDER.index("ollama")
        dlg.openai_preset_row.set_selected(ollama_idx)
        ollama = OPENAI_COMPAT_PRESETS["ollama"]
        assert dlg.openai_base_url_row.get_text() == ollama.base_url
        assert dlg.openai_model_row.get_text() == ollama.default_model
        assert (
            dlg.translation_credentials_group.get_description()
            == "Optional for local servers"
        )
        saved = load_preferences(config_dir=str(tmp_path)).translation_settings
        assert saved.openai_preset == "ollama"
        assert saved.openai_base_url == "http://localhost:11434/v1"
        assert saved.openai_model == "llama3.2"

        # Select OpenRouter -> updates URL & model and shows key required status.
        or_idx = OPENAI_COMPAT_PRESET_ORDER.index("openrouter")
        dlg.openai_preset_row.set_selected(or_idx)
        assert dlg.openai_base_url_row.get_text() == "https://openrouter.ai/api/v1"
        assert dlg.openai_model_row.get_text() == "openai/gpt-4o-mini"
        assert dlg.translation_credentials_group.get_description() == "No API key saved"

        # Select Custom -> keeps current URL and model intact instead of blanking them.
        custom_idx = OPENAI_COMPAT_PRESET_ORDER.index("custom")
        dlg.openai_preset_row.set_selected(custom_idx)
        assert dlg.openai_base_url_row.get_text() == "https://openrouter.ai/api/v1"
        assert dlg.openai_model_row.get_text() == "openai/gpt-4o-mini"

        dlg.openai_base_url_row.set_text("http://localhost:8080/v1")
        dlg.openai_model_row.set_text("my-local-llm")
        assert (
            dlg.translation_credentials_group.get_description()
            == "Optional for local servers"
        )
        saved_custom = load_preferences(config_dir=str(tmp_path)).translation_settings
        assert saved_custom.openai_preset == "custom"
        assert saved_custom.openai_base_url == "http://localhost:8080/v1"
        assert saved_custom.openai_model == "my-local-llm"
    finally:
        win.destroy()


@pytestmark_gtk
def test_save_and_load_translation_settings_never_leaks_api_key(tmp_path, monkeypatch):
    monkeypatch.delenv("DEEPL_API_KEY", raising=False)
    received: list[AppPreferences] = []
    emitted: list[AppPreferences] = []

    initial = AppPreferences(
        translation_settings=TranslationSettings(
            custom_instructions="Keep dialogue concise",
            glossary="Gsub = Gsub",
        )
    )
    win, dlg, store = _make_dialog(
        tmp_path,
        prefs=initial,
        on_change=received.append,
        initial_page="translation",
    )
    dlg.connect("preferences-changed", lambda _d, p: emitted.append(p))
    try:
        deepl_idx = PROVIDER_ORDER.index("deepl")
        dlg.translation_provider_row.set_selected(deepl_idx)
        dlg.deepl_free_api_row.set_active(False)
        dlg.deepl_formality_row.set_selected(1)  # "more"
        dlg.api_key_row.set_text("deepl-secret-token-999")
        assert dlg.flush_pending_api_key() is True

        # Select Japanese as source and Arabic as target.
        src_codes = [c for c, _ in dlg._source_lang_choices]
        tgt_codes = [c for c, _ in dlg._target_lang_choices]
        dlg.default_source_lang_row.set_selected(src_codes.index("ja"))
        dlg.default_target_lang_row.set_selected(tgt_codes.index("ar"))
        dlg.batch_size_row.set_value(35)
        dlg.timeout_seconds_row.set_value(120)
        dlg.skip_comments_row.set_active(False)
        dlg.rtl_polish_row.set_active(False)

        assert received
        assert emitted
        reloaded = load_preferences(config_dir=str(tmp_path))
        ts = reloaded.translation_settings
        assert ts.provider == "deepl"
        assert ts.deepl_use_free_api is False
        assert ts.deepl_formality == "more"
        assert ts.source_language == "ja"
        assert ts.target_language == "ar"
        assert ts.batch_size == 35
        assert ts.timeout_seconds == 120
        assert ts.skip_comments is False
        assert ts.apply_rtl_polish is False
        # Unexposed panel fields must be preserved across dialog edits.
        assert ts.custom_instructions == "Keep dialogue concise"
        assert ts.glossary == "Gsub = Gsub"

        # API key is persisted in SecretStore and NEVER leaked into config.json.
        assert store.get_stored_key("deepl") == ("deepl-secret-token-999", "file")
        config_text = (tmp_path / "config.json").read_text(encoding="utf-8")
        assert "deepl-secret-token-999" not in config_text
        config_data = json.loads(config_text)
        assert "api_key" not in config_data.get("translation_settings", {})
    finally:
        win.destroy()


@pytestmark_gtk
def test_secret_store_save_clear_switch_keyring_and_env_status(tmp_path, monkeypatch):
    for var in (
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "DEEPL_API_KEY",
        "LIBRETRANSLATE_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)

    win, dlg, store = _make_dialog(
        tmp_path,
        prefs=AppPreferences(
            translation_settings=TranslationSettings(
                provider="openai_compat", openai_preset="openai"
            )
        ),
        initial_page="translation",
    )
    try:
        assert dlg.api_key_row.get_text() == ""
        assert dlg.api_key_clear_button.get_sensitive() is False
        assert dlg.translation_credentials_group.get_description() == "No API key saved"

        # Save OpenAI key -> debounced until flushed, then persisted to local fallback file with 0600 note.
        dlg.api_key_row.set_text("sk-openai-abc")
        assert dlg.api_key_clear_button.get_sensitive() is True
        assert store.get_stored_key("openai_compat") == ("", "none")
        assert dlg.flush_pending_api_key() is True
        assert store.get_stored_key("openai_compat") == ("sk-openai-abc", "file")
        assert dlg.api_key_clear_button.get_sensitive() is True
        assert (
            dlg.translation_credentials_group.get_description()
            == "Stored in local config file (0600 permissions)"
        )

        # Switch to Gemini -> entry loads empty, OpenAI key stays untouched.
        dlg.translation_provider_row.set_selected(PROVIDER_ORDER.index("gemini"))
        assert dlg.api_key_row.get_text() == ""
        assert store.get_stored_key("openai_compat") == ("sk-openai-abc", "file")
        dlg.api_key_row.set_text("gem-key-123")
        assert dlg.flush_pending_api_key() is True
        assert store.get_stored_key("gemini") == ("gem-key-123", "file")

        # Switch to LibreTranslate -> optional for local servers when empty.
        dlg.translation_provider_row.set_selected(PROVIDER_ORDER.index("libretranslate"))
        assert dlg.api_key_row.get_text() == ""
        assert (
            dlg.translation_credentials_group.get_description()
            == "Optional for local servers"
        )

        # Switch back to OpenAI -> loads stored key without overwriting.
        dlg.translation_provider_row.set_selected(PROVIDER_ORDER.index("openai_compat"))
        assert dlg.api_key_row.get_text() == "sk-openai-abc"
        assert (
            dlg.translation_credentials_group.get_description()
            == "Stored in local config file (0600 permissions)"
        )

        # Clear button removes OpenAI key while preserving Gemini key.
        dlg.api_key_clear_button.emit("clicked")
        assert dlg.api_key_row.get_text() == ""
        assert dlg.api_key_clear_button.get_sensitive() is False
        assert store.get_stored_key("openai_compat") == ("", "none")
        assert store.get_stored_key("gemini") == ("gem-key-123", "file")
        assert dlg.translation_credentials_group.get_description() == "No API key saved"

        # Environment variable override displays env var name and never writes it to store.
        monkeypatch.setenv("OPENAI_API_KEY", "sk-env-override")
        dlg.translation_provider_row.set_selected(PROVIDER_ORDER.index("gemini"))
        dlg.translation_provider_row.set_selected(PROVIDER_ORDER.index("openai_compat"))
        assert dlg.api_key_row.get_text() == ""
        assert store.get_stored_key("openai_compat") == ("", "none")
        assert (
            dlg.translation_credentials_group.get_description()
            == "Overridden by environment variable OPENAI_API_KEY"
        )
    finally:
        win.destroy()

    # Verify GNOME Keyring status message when SecretStore reports keyring source.
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    class _FakeKeyringStore(SecretStore):
        def __init__(self):
            super().__init__(config_dir=str(tmp_path), enable_keyring=False)
            self._keys: dict[str, str] = {"openai_compat": "sk-from-keyring"}

        def get_stored_key(self, provider_id: str) -> tuple[str, str]:
            val = self._keys.get(provider_id, "")
            return (val, "keyring") if val else ("", "none")

        def set_api_key(self, provider_id: str, key: str) -> str:
            cleaned = (key or "").strip()
            if not cleaned:
                self._keys.pop(provider_id, None)
                return "cleared"
            self._keys[provider_id] = cleaned
            return "keyring"

        def delete_api_key(self, provider_id: str) -> None:
            self._keys.pop(provider_id, None)

    win2, dlg2, _fake = _make_dialog(
        tmp_path,
        prefs=AppPreferences(
            translation_settings=TranslationSettings(provider="openai_compat")
        ),
        secret_store=_FakeKeyringStore(),
        initial_page="translation",
    )
    try:
        assert dlg2.api_key_row.get_text() == "sk-from-keyring"
        assert (
            dlg2.translation_credentials_group.get_description()
            == "Stored securely in GNOME Keyring"
        )
    finally:
        win2.destroy()


@pytestmark_gtk
def test_connection_success_and_failure_paths(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    gate = threading.Event()
    calls: list[tuple[TranslationSettings, str]] = []

    def fake_ok(settings: TranslationSettings, api_key: str = "") -> tuple[bool, str]:
        calls.append((settings, api_key))
        gate.wait(timeout=2.0)
        return True, "Connected (12 models available)."

    monkeypatch.setattr(PROVIDERS["openai_compat"], "test_connection", fake_ok)

    win, dlg, store = _make_dialog(
        tmp_path,
        prefs=AppPreferences(
            translation_settings=TranslationSettings(provider="openai_compat")
        ),
        initial_page="translation",
    )
    try:
        dlg.api_key_row.set_text("sk-conn-test")
        dlg.test_connection_button.emit("clicked")

        assert dlg.test_connection_spinner.get_visible() is True
        assert dlg.test_connection_button.get_sensitive() is False
        assert dlg.test_connection_row.get_subtitle() == "Testing connection…"

        gate.set()
        _wait_until(lambda: not dlg._testing_connection)

        assert len(calls) == 1
        assert calls[0][0].provider == "openai_compat"
        assert calls[0][1] == "sk-conn-test"
        assert dlg.test_connection_spinner.get_visible() is False
        assert dlg.test_connection_button.get_sensitive() is True
        assert (
            dlg.test_connection_row.get_subtitle() == "Connected (12 models available)."
        )
        assert dlg.test_connection_icon.get_visible() is True
        assert dlg.test_connection_icon.get_icon_name() == "emblem-ok-symbolic"
        assert dlg.test_connection_icon.has_css_class("success") is True
        assert dlg.test_connection_icon.has_css_class("error") is False

        # Failure path (also exercises special characters < & > safely).
        def fake_fail(
            settings: TranslationSettings, api_key: str = ""
        ) -> tuple[bool, str]:
            calls.append((settings, api_key))
            return False, "Auth error <401> & rejected"

        monkeypatch.setattr(PROVIDERS["openai_compat"], "test_connection", fake_fail)
        monkeypatch.setenv("OPENAI_API_KEY", "sk-env-wins")
        dlg.test_connection_button.emit("clicked")
        _wait_until(lambda: not dlg._testing_connection)

        assert calls[-1][1] == "sk-env-wins"
        assert dlg.test_connection_row.get_subtitle() == "Auth error <401> & rejected"
        assert dlg.test_connection_icon.get_visible() is True
        assert dlg.test_connection_icon.get_icon_name() == "dialog-error-symbolic"
        assert dlg.test_connection_icon.has_css_class("error") is True
        assert dlg.test_connection_icon.has_css_class("success") is False
    finally:
        gate.set()
        win.destroy()
        _pump(10)


@pytestmark_gtk
def test_reset_to_defaults_resets_translation_settings_but_keeps_keys(
    tmp_path, monkeypatch
):
    for var in ("OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    custom = AppPreferences(
        translation_settings=TranslationSettings(
            provider="gemini",
            source_language="fr",
            target_language="ar",
            gemini_model="gemini-2.5-pro",
            batch_size=50,
            timeout_seconds=180,
            skip_comments=False,
            apply_rtl_polish=False,
            custom_instructions="Formal tone",
            glossary="Hero = بطل",
        )
    )
    store = SecretStore(config_dir=str(tmp_path), enable_keyring=False)
    store.set_api_key("gemini", "gem-keep-me")
    store.set_api_key("openai_compat", "oai-keep-me")

    win, dlg, _store = _make_dialog(
        tmp_path,
        prefs=custom,
        secret_store=store,
        initial_page="translation",
    )
    try:
        assert dlg.api_key_row.get_text() == "gem-keep-me"
        dlg._apply_reset_to_defaults()

        defaults = TranslationSettings()
        assert dlg.get_preferences().translation_settings == defaults
        assert (
            load_preferences(config_dir=str(tmp_path)).translation_settings == defaults
        )

        # Stored API keys survive Reset to Defaults untouched.
        assert store.get_stored_key("gemini") == ("gem-keep-me", "file")
        assert store.get_stored_key("openai_compat") == ("oai-keep-me", "file")

        # Switching back to Gemini reloads the untouched stored key.
        dlg.translation_provider_row.set_selected(PROVIDER_ORDER.index("gemini"))
        assert dlg.api_key_row.get_text() == "gem-keep-me"
    finally:
        win.destroy()


@pytestmark_gtk
def test_initial_translation_provider_previews_without_overwriting_saved_provider(
    tmp_path, monkeypatch
):
    from gsub.preferences import save_preferences

    monkeypatch.delenv("DEEPL_API_KEY", raising=False)
    initial = AppPreferences(
        translation_settings=TranslationSettings(provider="google_free")
    )
    save_preferences(initial, config_dir=str(tmp_path))

    received: list[AppPreferences] = []
    emitted: list[AppPreferences] = []
    win, dlg, store = _make_dialog(
        tmp_path,
        prefs=initial,
        on_change=received.append,
        initial_page="translation",
        initial_translation_provider="deepl",
    )
    dlg.connect("preferences-changed", lambda _d, p: emitted.append(p))
    try:
        # DeepL UI is displayed, but saved default provider is untouched and no change fired.
        assert dlg.translation_provider_row.get_selected() == PROVIDER_ORDER.index("deepl")
        assert dlg.deepl_free_api_row.get_visible() is True
        assert dlg.deepl_formality_row.get_visible() is True
        assert dlg.api_key_row.get_visible() is True
        assert received == []
        assert emitted == []
        assert dlg.get_preferences().translation_settings.provider == "google_free"
        assert (
            load_preferences(config_dir=str(tmp_path)).translation_settings.provider
            == "google_free"
        )

        # Typing & flushing a DeepL API key stores under "deepl" and notifies listeners
        # without overwriting the saved default provider.
        dlg.api_key_row.set_text("deepl-preview-key")
        assert dlg.flush_pending_api_key() is True
        assert store.get_stored_key("deepl") == ("deepl-preview-key", "file")
        assert len(received) == 1
        assert len(emitted) == 1
        assert received[-1].translation_settings.provider == "google_free"
        assert (
            load_preferences(config_dir=str(tmp_path)).translation_settings.provider
            == "google_free"
        )

        # Editing a DeepL-specific option while previewing persists that option
        # without corrupting the saved default provider or credentials description.
        dlg.deepl_free_api_row.set_active(False)
        reloaded = load_preferences(config_dir=str(tmp_path)).translation_settings
        assert reloaded.deepl_use_free_api is False
        assert reloaded.provider == "google_free"
        assert (
            dlg.translation_credentials_group.get_description()
            == "Stored in local config file (0600 permissions)"
        )

        # Test Connection tests the currently visible provider (DeepL) with its key.
        test_calls: list[tuple[TranslationSettings, str]] = []

        def fake_deepl_test(settings: TranslationSettings, api_key: str = ""):
            test_calls.append((settings, api_key))
            return True, "DeepL OK"

        monkeypatch.setattr(PROVIDERS["deepl"], "test_connection", fake_deepl_test)
        dlg.test_connection_button.emit("clicked")
        _wait_until(lambda: not dlg._testing_connection)
        assert len(test_calls) == 1
        assert test_calls[0][0].provider == "deepl"
        assert test_calls[0][0].deepl_use_free_api is False
        assert test_calls[0][1] == "deepl-preview-key"

        # Explicitly choosing another provider in the dropdown exits preview-only mode.
        dlg.translation_provider_row.set_selected(PROVIDER_ORDER.index("openai_compat"))
        assert dlg.get_preferences().translation_settings.provider == "openai_compat"
        assert (
            load_preferences(config_dir=str(tmp_path)).translation_settings.provider
            == "openai_compat"
        )
    finally:
        win.destroy()
        _pump(10)


@pytestmark_gtk
def test_select_translation_provider_emit_false_and_true(tmp_path, monkeypatch):
    from gsub.preferences import save_preferences

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    initial = AppPreferences(
        translation_settings=TranslationSettings(provider="google_free")
    )
    save_preferences(initial, config_dir=str(tmp_path))

    store = SecretStore(config_dir=str(tmp_path), enable_keyring=False)
    store.set_api_key("openai_compat", "sk-existing-oai")

    received: list[AppPreferences] = []
    emitted: list[AppPreferences] = []
    win, dlg, _store = _make_dialog(
        tmp_path,
        prefs=initial,
        on_change=received.append,
        secret_store=store,
        initial_page="translation",
    )
    dlg.connect("preferences-changed", lambda _d, p: emitted.append(p))
    try:
        assert dlg.select_translation_provider("not-a-provider", emit=False) is False
        assert received == []
        assert emitted == []

        assert dlg.select_translation_provider("openai_compat", emit=False) is True
        assert dlg.translation_provider_row.get_selected() == PROVIDER_ORDER.index(
            "openai_compat"
        )
        assert dlg.openai_base_url_row.get_visible() is True
        assert dlg.api_key_row.get_text() == "sk-existing-oai"
        assert received == []
        assert emitted == []
        assert dlg.get_preferences().translation_settings.provider == "google_free"
        assert (
            load_preferences(config_dir=str(tmp_path)).translation_settings.provider
            == "google_free"
        )

        # Calling with emit=True clears preview-only mode and persists the selection.
        assert dlg.select_translation_provider("openai_compat", emit=True) is True
        assert len(received) == 1
        assert len(emitted) == 1
        assert received[-1].translation_settings.provider == "openai_compat"
        assert (
            load_preferences(config_dir=str(tmp_path)).translation_settings.provider
            == "openai_compat"
        )
    finally:
        win.destroy()


@pytestmark_gtk
@pytest.mark.parametrize(
    ("provider_id", "mutate_row"),
    [
        ("openai_compat", lambda d: d.openai_base_url_row.set_text("https://example.invalid/v1")),
        ("openai_compat", lambda d: d.openai_model_row.set_text("gpt-4.1-mini")),
        ("gemini", lambda d: d.gemini_model_row.set_text("gemini-2.5-pro")),
        ("deepl", lambda d: d.deepl_free_api_row.set_active(False)),
        ("libretranslate", lambda d: d.libretranslate_url_row.set_text("http://localhost:5050")),
        ("openai_compat", lambda d: d.timeout_seconds_row.set_value(95)),
    ],
)
def test_editing_connection_settings_mid_test_invalidates_and_reenables_button(
    tmp_path, monkeypatch, provider_id, mutate_row
):
    gate = threading.Event()
    started = threading.Event()

    def slow_test(_settings: TranslationSettings, _api_key: str = ""):
        started.set()
        gate.wait(timeout=2.0)
        return True, "Stale success that must be ignored"

    monkeypatch.setattr(PROVIDERS[provider_id], "test_connection", slow_test)

    win, dlg, _store = _make_dialog(
        tmp_path,
        prefs=AppPreferences(
            translation_settings=TranslationSettings(provider=provider_id)
        ),
        initial_page="translation",
    )
    try:
        dlg.test_connection_button.emit("clicked")
        assert started.wait(timeout=1.0)
        assert dlg._testing_connection is True
        assert dlg.test_connection_button.get_sensitive() is False
        assert dlg.test_connection_spinner.get_visible() is True

        # Editing the connection-affecting control immediately invalidates the test
        # and re-enables the Test button without waiting for the worker.
        mutate_row(dlg)
        assert dlg._testing_connection is False
        assert dlg.test_connection_button.get_sensitive() is True
        assert dlg.test_connection_spinner.get_visible() is False
        assert dlg.test_connection_icon.get_visible() is False
        assert (
            dlg.test_connection_row.get_subtitle()
            == "Verify provider reachability and credentials"
        )

        # Let the stale worker finish and drain GLib idle callbacks; UI stays reset.
        gate.set()
        time.sleep(0.05)
        _pump(40)
        assert dlg.test_connection_button.get_sensitive() is True
        assert dlg.test_connection_icon.get_visible() is False
        assert (
            dlg.test_connection_row.get_subtitle()
            == "Verify provider reachability and credentials"
        )
    finally:
        gate.set()
        win.destroy()
        _pump(10)


@pytestmark_gtk
def test_api_key_typing_is_debounced_and_flushes_on_timer(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    writes: list[tuple[str, str]] = []
    received: list[AppPreferences] = []
    emitted: list[AppPreferences] = []

    store = SecretStore(config_dir=str(tmp_path), enable_keyring=False)
    real_set = store.set_api_key

    def spy_set(provider_id: str, key: str) -> str:
        writes.append((provider_id, key))
        return real_set(provider_id, key)

    monkeypatch.setattr(store, "set_api_key", spy_set)

    win, dlg, _store = _make_dialog(
        tmp_path,
        prefs=AppPreferences(
            translation_settings=TranslationSettings(provider="openai_compat")
        ),
        on_change=received.append,
        secret_store=store,
        initial_page="translation",
    )
    dlg.connect("preferences-changed", lambda _d, p: emitted.append(p))
    try:
        # Rapid typing triggers zero synchronous SecretStore writes or change callbacks.
        for partial in ("s", "sk", "sk-1", "sk-12", "sk-final-key"):
            dlg.api_key_row.set_text(partial)

        assert writes == []
        assert received == []
        assert emitted == []
        assert dlg.api_key_clear_button.get_sensitive() is True
        assert dlg._api_key_debounce_id != 0

        # Waiting for the debounce window commits exactly one write with the final text.
        _wait_until(lambda: len(writes) == 1, timeout=2.0)
        assert writes == [("openai_compat", "sk-final-key")]
        assert len(received) == 1
        assert len(emitted) == 1
        assert store.get_stored_key("openai_compat") == ("sk-final-key", "file")
        assert dlg._api_key_debounce_id == 0
    finally:
        win.destroy()
        _pump(10)


@pytestmark_gtk
def test_api_key_flushes_on_provider_switch_test_click_close_and_cancels_on_clear(
    tmp_path, monkeypatch
):
    for var in ("OPENAI_API_KEY", "GEMINI_API_KEY", "DEEPL_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    writes: list[tuple[str, str]] = []
    deletes: list[str] = []
    received: list[AppPreferences] = []

    store = SecretStore(config_dir=str(tmp_path), enable_keyring=False)
    real_set = store.set_api_key
    real_delete = store.delete_api_key

    def spy_set(provider_id: str, key: str) -> str:
        writes.append((provider_id, key))
        return real_set(provider_id, key)

    def spy_delete(provider_id: str) -> None:
        deletes.append(provider_id)
        return real_delete(provider_id)

    monkeypatch.setattr(store, "set_api_key", spy_set)
    monkeypatch.setattr(store, "delete_api_key", spy_delete)

    win, dlg, _store = _make_dialog(
        tmp_path,
        prefs=AppPreferences(
            translation_settings=TranslationSettings(provider="openai_compat")
        ),
        on_change=received.append,
        secret_store=store,
        initial_page="translation",
    )
    try:
        # 1. Switching provider flushes pending key to the PREVIOUS provider first.
        dlg.api_key_row.set_text("sk-oai-pending")
        assert writes == []
        dlg.translation_provider_row.set_selected(PROVIDER_ORDER.index("gemini"))
        assert writes == [("openai_compat", "sk-oai-pending")]
        assert store.get_stored_key("openai_compat") == ("sk-oai-pending", "file")
        assert store.get_stored_key("gemini") == ("", "none")
        assert dlg.api_key_row.get_text() == ""
        assert dlg._api_key_debounce_id == 0

        # 2. Clicking Test Connection flushes pending key BEFORE running the test.
        seen_keys: list[str] = []

        def fake_gemini_test(_settings: TranslationSettings, api_key: str = ""):
            seen_keys.append(api_key)
            return True, "Gemini OK"

        monkeypatch.setattr(PROVIDERS["gemini"], "test_connection", fake_gemini_test)
        dlg.api_key_row.set_text("gem-test-flush")
        assert len(writes) == 1
        dlg.test_connection_button.emit("clicked")
        assert writes[-1] == ("gemini", "gem-test-flush")
        assert dlg._api_key_debounce_id == 0
        _wait_until(lambda: not dlg._testing_connection)
        assert seen_keys == ["gem-test-flush"]

        # 3. Clicking Clear cancels pending debounce without writing the unsaved text.
        writes_before_clear = len(writes)
        dlg.api_key_row.set_text("gem-never-write-me")
        assert dlg._api_key_debounce_id != 0
        dlg.api_key_clear_button.emit("clicked")
        assert len(writes) == writes_before_clear
        assert deletes == ["gemini"]
        assert dlg._api_key_debounce_id == 0
        assert store.get_stored_key("gemini") == ("", "none")

        # 4. Closing dialog flushes pending key immediately and cancels the timer.
        dlg.translation_provider_row.set_selected(PROVIDER_ORDER.index("deepl"))
        received_before_close = len(received)
        dlg.api_key_row.set_text("deepl-flush-on-close")
        assert dlg._api_key_debounce_id != 0
        dlg.emit("closed")
        assert writes[-1] == ("deepl", "deepl-flush-on-close")
        assert store.get_stored_key("deepl") == ("deepl-flush-on-close", "file")
        assert len(received) == received_before_close + 1
        assert dlg._api_key_debounce_id == 0

        # Waiting past the debounce window must not fire any stray callbacks.
        writes_after_close = len(writes)
        time.sleep(0.42)
        _pump(30)
        assert len(writes) == writes_after_close
    finally:
        win.destroy()
        _pump(10)

    # 5. Presenting & tearing down parent window flushes safely without leaving a timer.
    win2, dlg2, _store2 = _make_dialog(
        tmp_path,
        prefs=AppPreferences(
            translation_settings=TranslationSettings(provider="openai_compat")
        ),
        secret_store=store,
        initial_page="translation",
    )
    win2.set_content(Gtk.Box())
    win2.present()
    _pump(15)
    dlg2.present(win2)
    _pump(15)
    dlg2.api_key_row.set_text("sk-flushed-on-unrealize")
    assert dlg2._api_key_debounce_id != 0
    win2.destroy()
    _pump(15)
    assert dlg2._api_key_debounce_id == 0
    assert store.get_stored_key("openai_compat") == ("sk-flushed-on-unrealize", "file")

    # 6. Direct dialog destroy cancels any lingering timer cleanly without firing later.
    writes_before_destroy = len(writes)
    win3, dlg3, _store3 = _make_dialog(
        tmp_path,
        prefs=AppPreferences(
            translation_settings=TranslationSettings(provider="openai_compat")
        ),
        secret_store=store,
        initial_page="translation",
    )
    try:
        dlg3.api_key_row.set_text("sk-cancelled-on-destroy")
        assert dlg3._api_key_debounce_id != 0
        dlg3.emit("destroy")
        assert dlg3._api_key_debounce_id == 0
        time.sleep(0.42)
        _pump(30)
        assert len(writes) == writes_before_destroy
    finally:
        win3.destroy()
        _pump(10)
